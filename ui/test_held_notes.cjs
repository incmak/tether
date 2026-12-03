const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

function load(file, imports = {}, globals = {}) {
  const source = readFileSync(join(__dirname, 'src', file), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    fileName: file,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  })
  const exports = {}
  runInNewContext(outputText, { exports, require: name => imports[name] ?? {}, URLSearchParams, AbortController, ...globals }, { filename: file })
  return exports
}

const imports = { './api': { errorText: error => error.message } }
const { chipLabel, closeDraft, dropNotes, editPrompt, makePrompt, sendPrompt } = load('fridayNotes.ts', imports)
const { followNote, otherTopics, placeAfterDrop, withAppended } = load('heldNoteFocus.ts')
const docs = { id: 'T1', title: 'Docs', chat: '', state: 'open', notes: [{ text: 'Keep this.', at: 100 }] }
const api = {
  id: 'T2', title: 'API', chat: '', state: 'open',
  notes: [{ text: 'Use port 8080.', at: 101 }, { text: 'Keep the route.', at: 102 }],
}

for (const [name, ids, id, old, expected] of [
  ['puts later topics before earlier topics', ['T1', 'T2', 'T3'], 'T2', undefined, ['T3', 'T1']],
  ['keeps the list order after the first topic', ['T1', 'T2', 'T3'], 'T1', ['T3', 'T2'], ['T2', 'T3']],
  ['puts the nearest earlier topic first after dropping the last topic', ['T1', 'T2', 'T3'], 'T3', undefined, ['T2', 'T1']],
  ['has no fallback after dropping the only topic', ['T1'], 'T1', undefined, []],
  ['includes a new topic before the dropped topic', ['T3', 'T1'], 'T1', undefined, ['T3']],
  ['keeps the old order and appends new topics when the dropped topic is gone', ['T3', 'T2'], 'T1', ['T2'], ['T2', 'T3']],
  ['keeps an old topic that left after the topics on screen when the dropped topic is gone', ['T3'], 'T1', ['T2'], ['T3', 'T2']],
  ['keeps the old topics when the list is empty', [], 'T1', ['T2'], ['T2']],
  ['keeps a topic that left the list after the later and earlier topics', ['T1', 'T3'], 'T1', ['T2', 'T3'], ['T3', 'T2']],
  ['keeps the only other topic after it left the list', ['T1'], 'T1', ['T2'], ['T2']],
]) {
  test(`otherTopics ${name}`, () => {
    assert.deepEqual(Array.from(otherTopics(ids, id, old)), expected)
  })
}

const twin = { at: 1, text: 'Twin' }
const between = { at: 2, text: 'Between' }
const afterTwin = { at: 3, text: 'After' }
const end = { at: 4, text: 'End' }
const threeTwins = [twin, between, twin, afterTwin, twin, end]

test('a refused removal follows the middle twin after the first twin is removed', () => {
  assert.equal(followNote(threeTwins, [between, twin, afterTwin, twin, end], [2, 3, 4, 5, 1, 0]), 1)
})

test('a refused removal follows After when the tapped middle twin is gone', () => {
  assert.equal(followNote(threeTwins, [twin, between, afterTwin, twin, end], [2, 3, 4, 5, 1, 0]), 2)
})

test('a successful removal of Between follows the next twin even if the first twin is also gone', () => {
  assert.equal(followNote(threeTwins, [twin, afterTwin, twin, end], [2, 3, 4, 5, 0]), 0)
})

test('a new note with the same text at a different time cannot stand in for an old note', () => {
  assert.equal(followNote([twin], [{ ...twin, at: 2 }], [0]), -1)
})

function order(tapped, length) {
  const wanted = [tapped]
  for (let index = tapped + 1; index < length; index++) wanted.push(index)
  for (let index = tapped - 1; index >= 0; index--) wanted.push(index)
  return wanted
}

const outcomesByKind = {
  removal: ['success', 'no-answer'],
  refusal: ['refused', 'no-answer'],
  untouched: ['refused', 'no-answer'],
}

function focusFailures(rule, maxLength, { stale = false } = {}) {
  const kinds = [{ at: 1, text: 'T' }, { at: 2, text: 'T' }, { at: 3, text: 'U' }]
  const appendBefore = [null, { at: 8, text: 'T' }, { at: 8, text: 'U' }]
  const appendAfter = [null, { at: 9, text: 'T' }, { at: 9, text: 'U' }]
  const codes = new Map([...kinds, ...appendBefore.slice(1), ...appendAfter.slice(1)].map((note, index) => [note, index]))
  const subsets = Array.from({ length: maxLength + 2 }, (_, size) => {
    const positions = Array.from({ length: size }, (_, index) => index)
    return Array.from({ length: 2 ** size }, (_, mask) => positions.filter(index => mask & (1 << index)))
  })
  let befores = 0, histories = 0
  const counts = {
    success: { groups: 0, agreed: 0, ambiguous: 0, failures: 0 },
    refused: { groups: 0, agreed: 0, ambiguous: 0, failures: 0 },
    'no-answer': { groups: 0, agreed: 0, ambiguous: 0, failures: 0 },
  }
  const failures = []
  for (let length = 1; length <= maxLength; length++) {
    const identities = Array.from({ length }, (_, index) => index)
    for (let encoding = 0; encoding < kinds.length ** length; encoding++) {
      const before = identities.map(index => kinds[Math.floor(encoding / (kinds.length ** index)) % kinds.length])
      befores++
      for (const tapped of identities) {
        const wanted = order(tapped, length)
        const byObservation = new Map()
        const observe = (after, key, truth, outcomes) => {
          for (const outcome of outcomes) {
            const observation = `${outcome}:${key}`
            if (!byObservation.has(observation)) byObservation.set(observation, { after, outcome, truths: new Set() })
            byObservation.get(observation).truths.add(truth)
            histories++
          }
        }
        const beforeKey = stale && before.map(note => codes.get(note)).join('')
        for (const keptBefore of subsets[length]) {
          for (const addedBefore of appendBefore) {
            // Identities are positions in this value table, even for exact twins.
            const values = [...before, addedBefore]
            const current = addedBefore ? [...keptBefore, length] : keptBefore
            const currentValues = stale && current.map(identity => values[identity])
            const currentKey = stale && currentValues.map(note => codes.get(note)).join('')
            const contractResult = values[current[tapped]]?.text === before[tapped].text ? 'removal' : 'refusal'
            for (const kind of [contractResult, 'untouched']) {
              const outcomes = outcomesByKind[kind]
              const remaining = kind === 'removal' ? current.filter((_, index) => index !== tapped) : current
              for (const positions of subsets[remaining.length]) {
                const keptAfter = positions.map(index => remaining[index])
                const survivor = wanted.find(identity => keptAfter.includes(identity))
                const truth = keptAfter.indexOf(survivor)
                const beforeTruth = stale && identities.indexOf(survivor)
                const currentTruth = stale && current.indexOf(survivor)
                const keptValues = keptAfter.map(identity => values[identity])
                for (const addedAfter of appendAfter) {
                  const after = addedAfter ? [...keptValues, addedAfter] : keptValues
                  const key = after.map(note => codes.get(note)).join('')
                  observe(after, key, truth, outcomes)
                  if (stale) {
                    observe(before, beforeKey, beforeTruth, outcomes)
                    observe(currentValues, currentKey, currentTruth, outcomes)
                  }
                }
              }
            }
          }
        }
        for (const { after, outcome, truths } of byObservation.values()) {
          const count = counts[outcome]
          count.groups++
          if (truths.size === 1) count.agreed++
          else count.ambiguous++
          const actual = rule(before, after, tapped, outcome)
          if (!truths.has(actual)) {
            count.failures++
            if (failures.length < 20) {
              failures.push({ before, after, tapped, outcome, dropped: outcome === 'success', actual,
                truths: [...truths].sort((a, b) => a - b) })
            }
          }
        }
      }
    }
  }
  return { befores, histories, counts, failures }
}

test('placeAfterDrop agrees with the possible server drop histories', () => {
  assert.equal(typeof placeAfterDrop, 'function', 'heldNoteFocus.ts must export placeAfterDrop')
  assertDropHistories('placeAfterDrop exhaustive', 5)
})

function assertDropHistories(label, maxLength, options) {
  const start = performance.now()
  const { befores, histories, counts, failures } = focusFailures(
    (b, a, t, o) => placeAfterDrop(b, a, t, o === 'success'), maxLength, options,
  )
  const elapsed = (performance.now() - start).toFixed(1)
  console.log(`${label}: ${befores} befores, ${histories} histories in ${elapsed} ms`)
  for (const [outcome, count] of Object.entries(counts)) {
    console.log(`${outcome}: ${count.groups} groups, ${count.agreed} agreed, ${count.ambiguous} ambiguous, ${count.failures} failures`)
  }
  assert.deepEqual(Object.values(counts).map(count => count.failures), [0, 0, 0],
    `Failing groups (showing ${failures.length}):\n${failures.map(failure => JSON.stringify(failure)).join('\n')}`)
}

test('placeAfterDrop agrees when the screen shows a list from before the drop', () => {
  assertDropHistories('placeAfterDrop exhaustive with stale reads', 4, { stale: true })
})

function ce3c6e1aPlaceAfterDrop(before, after, tapped, dropped) {
  function fitLength(before, after) {
    let length = 0
    for (let k = 0; k < before.length && length < after.length; k++) {
      if (before[k].at === after[length].at && before[k].text === after[length].text) length++
    }
    return length
  }

  const order = [tapped]
  for (let k = tapped + 1; k < before.length; k++) order.push(k)
  for (let k = tapped - 1; k >= 0; k--) order.push(k)
  if (!dropped) return followNote(before, after, order)
  const rest = before.filter((_, k) => k !== tapped)
  if (fitLength(rest, after) < fitLength(before, after)) return followNote(before, after, order)
  return followNote(rest, after, order.slice(1).map(k => k > tapped ? k - 1 : k))
}

test('the stale drop oracle rejects the ce3c6e1a success rule', () => {
  const start = performance.now()
  const { counts, failures } = focusFailures(
    (b, a, t, o) => ce3c6e1aPlaceAfterDrop(b, a, t, o === 'success'), 4, { stale: true },
  )
  console.log(`ce3c6e1a success rule with stale reads in ${(performance.now() - start).toFixed(1)} ms: ${JSON.stringify(
    Object.fromEntries(Object.entries(counts).map(([outcome, count]) => [outcome, count.failures])))}`)
  console.log(`Sample: ${JSON.stringify(failures.find(failure => failure.outcome === 'success'))}`)
  assert.ok(counts.success.failures > 0)
})

test('the drop oracle rejects the dfecebc1 success rule', () => {
  const { counts, failures } = focusFailures(
    (b, a, t, o) => followNote(b, a, o === 'success' ? order(t, b.length).slice(1) : order(t, b.length)), 4,
  )
  assert.ok(counts.success.failures > 0)
  const note = { at: 1, text: 'T' }
  const sample = { before: [note, note, note], after: [note, note], tapped: 0, outcome: 'success',
    dropped: true, actual: 1, truths: [0] }
  assert.ok(failures.some(failure => JSON.stringify(failure) === JSON.stringify(sample)),
    `Expected the first of three exact twins to fail: ${JSON.stringify(failures)}`)
  console.log(`dfecebc1 success rule: ${JSON.stringify(Object.fromEntries(Object.entries(counts).map(([outcome, count]) => [outcome, count.failures])))}`)
  console.log(`Sample: ${JSON.stringify(sample)}`)
})

test('the drop oracle rejects a failure path that skips the tapped note', () => {
  const { counts, failures } = focusFailures(
    (b, a, t, o) => o === 'success' ? placeAfterDrop(b, a, t, true) : followNote(b, a, order(t, b.length).slice(1)), 4,
  )
  assert.ok(counts.refused.failures > 0)
  assert.ok(counts['no-answer'].failures > 0)
  console.log(`Failure path skips the tapped note: ${JSON.stringify(Object.fromEntries(Object.entries(counts).map(([outcome, count]) => [outcome, count.failures])))}`)
  console.log(`Sample: ${JSON.stringify(failures[0])}`)
})

const exactTwins = [twin, twin, twin]
const twoTwins = [twin, twin]
const nearTwins = [{ at: 3, text: 'A' }, { at: 1, text: 'T' }, { at: 2, text: 'T' }]
const [a, b, c] = [{ at: 1, text: 'A' }, { at: 2, text: 'B' }, { at: 3, text: 'C' }]
const distinct = [a, b, c]
const x = { at: 3, text: 'X' }

test('withAppended adds only the notes after the fitted prefix', () => {
  assert.deepEqual(withAppended([a, b], [a, b, c, x]), [a, b, c, x])
})

test('withAppended keeps the old list when no notes were appended', () => {
  assert.deepEqual(withAppended(distinct, [b, c]), distinct)
})

test('withAppended keeps the tapped note in place when the refreshed list omits it', () => {
  assert.deepEqual(withAppended([a, b], [b, c]), distinct)
})

test('withAppended counts exact twins and distinguishes the same text at a different time', () => {
  const laterTwin = { ...twin, at: 2 }
  assert.deepEqual(withAppended(twoTwins, exactTwins), exactTwins)
  assert.deepEqual(withAppended(twoTwins, [twin, laterTwin]), [twin, twin, laterTwin])
  assert.deepEqual(withAppended(twoTwins, [twin]), twoTwins)
})

test('withAppended adds nothing on a second call with the same list', () => {
  const list = [b, c]
  const extended = withAppended([a, b], list)
  assert.deepEqual(withAppended(extended, list), extended)
})

for (const { name, before, after, tapped, dropped, expected } of [
  { name: 'removing the first of three exact twins focuses the new first twin',
    before: exactTwins, after: twoTwins, tapped: 0, dropped: true, expected: 0 },
  { name: 'removing the middle of three exact twins focuses the next twin',
    before: exactTwins, after: twoTwins, tapped: 1, dropped: true, expected: 1 },
  { name: 'removing the last of three exact twins focuses the previous twin',
    before: exactTwins, after: twoTwins, tapped: 2, dropped: true, expected: 1 },
  { name: 'a refused removal keeps focus on the unchanged middle exact twin',
    before: exactTwins, after: exactTwins, tapped: 1, dropped: false, expected: 1 },
  { name: 'a successful drop that removed a later near twin keeps focus on the tapped note',
    before: nearTwins, after: [nearTwins[1]], tapped: 1, dropped: true, expected: 0 },
  { name: 'a stale list after removing A focuses B',
    before: distinct, after: distinct, tapped: 0, dropped: true, expected: 1 },
  { name: 'a stale list after removing B focuses C',
    before: distinct, after: distinct, tapped: 1, dropped: true, expected: 2 },
  { name: 'a stale list after removing C focuses B',
    before: distinct, after: distinct, tapped: 2, dropped: true, expected: 1 },
  { name: 'a stale list after removing the only note has no note to focus',
    before: [a], after: [a], tapped: 0, dropped: true, expected: -1 },
  { name: 'a stale list after removing the first twin focuses the next twin',
    before: exactTwins, after: exactTwins, tapped: 0, dropped: true, expected: 1 },
  { name: 'a stale list after removing the last twin focuses the previous twin',
    before: exactTwins, after: exactTwins, tapped: 2, dropped: true, expected: 1 },
  { name: 'a read after X is removed keeps focus on the tapped twin when the later twin was dropped',
    before: [x, twin, twin], after: twoTwins, tapped: 1, dropped: true, expected: 0 },
]) {
  test(name, () => {
    const actual = placeAfterDrop(before, after, tapped, dropped)
    assert.equal(actual, expected, JSON.stringify({ before, after, tapped, dropped, expected, actual }))
  })
}

test('one topic shows its title and note count', () => {
  const { lead, count } = chipLabel([api])
  assert.equal(lead, 'Held for API')
  assert.equal(count, '2')
})

test('two topics show the topic count and the sum of their notes', () => {
  const { lead, count } = chipLabel([docs, api])
  assert.equal(lead, 'Held: 2 topics')
  assert.equal(count, '3')
})

test('Friday needs a confirmed topic ID before it can call the drop API', async () => {
  const request = () => assert.fail('The drop API must not be called without an ID')
  for (const args of [{ topic: 'API' }, { topic: 'API', id: 2, note: 1 }]) {
    const result = await dropNotes(request, args)
    assert.equal(result.error, 'Not deleted. Friday must read it back and hear yes first.')
  }
})

test('Friday sends the confirmed ID and uses the exact text for a note drop', async () => {
  const calls = []
  const request = (path, body) => {
    calls.push([path, { ...body }])
    return { dropped: body.note === undefined ? 'topic' : 'note', topic: 'API', left: 0 }
  }
  assert.equal((await dropNotes(request, { topic: 'unused', id: 'T2', note: 1, text: 'Keep the route.' })).ok, true)
  assert.equal((await dropNotes(request, { id: 'T2', count: 2, texts: ['A', 'B'] })).ok, true)
  assert.deepEqual(calls, [
    ['friday-notes/drop', { id: 'T2', note: 1, text: 'Keep the route.' }],
    ['friday-notes/drop', { id: 'T2', count: 2, texts: ['A', 'B'] }],
  ])
})

const grant = { id: 'T2', rev: 2, pane: '%42', thread: 'api-thread' }
const revision = { rev: 2, text: 'Run the checks.', summary: 'Adds a test step.', skill: null, at: 103 }
const draft = { state: 'ready', error: null, asked_close: false, revisions: [revision],
  chat: { pane: '%12', thread: 'draft-thread', name: 'Draft API' } }

test('sendPrompt refuses every incomplete grant without an API call', async () => {
  let calls = 0
  const request = () => { calls++ }
  for (const key of Object.keys(grant)) {
    const args = { ...grant, topic: 'API' }
    delete args[key]
    assert.equal((await sendPrompt(request, args)).error, 'Not sent. Friday must read it back and hear yes first.')
  }
  assert.equal(calls, 0)
})

test('sendPrompt sends the grant only and asks about close when the store claims the question', async () => {
  for (const [eligible, claimed] of [[true, true], [true, false], [false, false]]) {
    const calls = []
    const request = async (path, body) => {
      calls.push([path, { ...body }])
      if (path.endsWith('/draft-asked')) return { asked_close: true, ask_close: claimed }
      return { chat: 'API Server', rev: 2, length: 15, ask_close: eligible }
    }
    const result = await sendPrompt(request, { ...grant, topic: 'API', text: 'Forged' })
    assert.deepEqual({ ...result }, { ok: true, chat: 'API Server', rev: 2, length: 15, ask_close: claimed })
    assert.deepEqual(calls, [
      ['friday-notes/draft-send', grant],
      ...(eligible ? [['friday-notes/draft-asked', { id: 'T2' }]] : []),
    ])
  }
  let calls = 0
  const refused = await sendPrompt(async () => { calls++; throw new Error('The draft changed.') }, grant)
  assert.equal(refused.error, 'The draft changed.')
  assert.equal(calls, 1)
})

test('editPrompt refuses a missing, unfinished, or empty draft without an edit call', async () => {
  for (const value of [null, { ...draft, state: 'drafting' }, { ...draft, revisions: [] }]) {
    const calls = []
    const request = async (path, body) => { calls.push([path, body]); return { topics: [{ ...api, draft: value }] } }
    const result = await editPrompt(request, { topic: 'API', change: 'Add a step.' }, () => assert.fail('Watch started'))
    assert.equal(result.error, 'There is no finished prompt for API yet.')
    assert.deepEqual(calls, [['friday-notes?topic=API&scope=open', undefined]])
  }
})

test('makePrompt and editPrompt find open topics and watch only after success', async () => {
  for (const [tool, route, body] of [
    [makePrompt, 'draft', { id: 'T2' }],
    [editPrompt, 'draft-edit', { id: 'T2', rev: 2, edit: '  Add a step. ' }],
  ]) {
    const calls = []
    const request = async (path, payload) => {
      calls.push([path, payload && { ...payload }])
      return payload ? { state: 'drafting', chat: 'Draft API' } : { topics: [{ ...api, draft }] }
    }
    const result = await tool(request, { topic: 'API', change: '  Add a step. ' }, id => calls.push(['watch', id]))
    assert.deepEqual({ ...result }, { ok: true, topic: 'API', state: 'drafting', chat: 'Draft API' })
    assert.deepEqual(calls, [
      ['friday-notes?topic=API&scope=open', undefined], [`friday-notes/${route}`, body], ['watch', 'T2'],
    ])
    const error = await tool(async () => { throw new Error('Several topics match: API Docs, API Ops. Which one?') },
      { topic: 'API', change: 'Add a step.' }, () => assert.fail('Watch started'))
    assert.equal(error.error, 'Several topics match: API Docs, API Ops. Which one?')
  }
})

test('closeDraft uses the sent topic and its stored draft conversation, including on a repeated close', async () => {
  for (const state of ['ready', 'closed']) {
    const calls = []
    const request = async (path, body) => {
      calls.push([path, body && { ...body }])
      return { topics: [{ ...api, state: 'sent', draft: { ...draft, state } }] }
    }
    assert.equal((await closeDraft(request, { topic: 'API', pane: '%99', thread: 'wrong-thread' })).ok, true)
    assert.deepEqual(calls, [
      ['friday-notes?topic=API&scope=draft', undefined],
      ['friday-notes/draft-close', { id: 'T2', pane: '%12', thread: 'draft-thread' }],
    ])
  }
})

function fakeClock() {
  const timers = new Map()
  let now = 0
  let id = 0
  return {
    setTimeout(fn, delay) { timers.set(++id, { fn, at: now + delay }); return id },
    clearTimeout(id) { timers.delete(id) },
    async tick(ms) {
      const target = now + ms
      for (;;) {
        const next = [...timers].sort((a, b) => a[1].at - b[1].at)[0]
        if (!next || next[1].at > target) break
        const [id, { fn, at }] = next
        now = at
        timers.delete(id)
        await fn()
      }
      now = target
    },
  }
}

test('draft watch polls once per topic and speaks ready or failed exactly once', async () => {
  const clock = fakeClock()
  const { createDraftWatch } = load('fridayNotes.ts', imports, clock)
  let calls = 0
  let current = { ...draft, state: 'drafting' }
  const lines = []
  const watch = createDraftWatch(async path => {
    assert.equal(path, 'friday-notes')
    calls++
    return { topics: [{ ...api, draft: current }] }
  }, (text, show) => lines.push([text, show && { ...show }]))
  watch.start(api.id)
  watch.start(api.id)
  await clock.tick(2999)
  assert.equal(calls, 0)
  await clock.tick(1)
  assert.equal(calls, 1)
  assert.deepEqual(lines, [])
  current = draft
  await clock.tick(3000)
  await clock.tick(18000)
  assert.equal(calls, 2)
  assert.deepEqual(lines, [[
    'The prompt for API is ready, version 2. Adds a test step. Say send it to a chat, read all of it, or a change.',
    { id: 'T2', rev: 2 },
  ]])
  current = { ...draft, state: 'failed', error: 'The draft chat closed.' }
  watch.start(api.id)
  await clock.tick(6000)
  assert.equal(calls, 3)
  assert.deepEqual(lines.at(-1), ['The prompt for API failed. The draft chat closed.', undefined])
})

test('draft watch stops at seven minutes, on cleanup, and on a fetch error', async () => {
  const clock = fakeClock()
  const { createDraftWatch } = load('fridayNotes.ts', imports, clock)
  let calls = 0
  let fails = false
  const watch = createDraftWatch(async () => {
    calls++
    if (fails) throw new Error('Unavailable')
    return { topics: [{ ...api, draft: { ...draft, state: 'drafting' } }] }
  }, () => assert.fail('An unfinished draft must stay silent'))
  watch.start(api.id)
  await clock.tick(8 * 60 * 1000)
  assert.equal(calls, 139)
  watch.start(api.id)
  watch.start(docs.id)
  watch.clear()
  await clock.tick(3000)
  assert.equal(calls, 139)
  fails = true
  watch.start(api.id)
  await clock.tick(15000)
  assert.equal(calls, 140)
})

test('ending the call aborts a draft poll that is already in flight', async () => {
  const clock = fakeClock()
  const { createDraftWatch } = load('fridayNotes.ts', imports, clock)
  let signal
  let finishRead
  let announcements = 0
  const watch = createDraftWatch((path, body, abort) => {
    signal = abort
    return new Promise(resolve => { finishRead = resolve })
  }, () => { announcements++ })
  watch.start(api.id)
  const poll = clock.tick(3000)
  watch.clear()
  assert.equal(signal.aborted, true)
  finishRead({ topics: [{ ...api, draft }] })
  await poll
  assert.equal(announcements, 0)
})
