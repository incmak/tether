// Exercise the real hook with controlled browser events, requests and time.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

async function main() {
  let clock = 1000, effect, cleanup, calls = 0
  const states = [], timers = new Map(), events = new Map(), streams = [], signals = []
  let fail = false, nextTimer = 0
  const react = {
    useState(initial) { const at = states.length; states.push(initial); return [initial, value => { states[at] = value }] },
    useRef(value) { return { current: value } },
    useCallback(fn) { return fn },
    useEffect(fn) { effect = fn },
  }
  class Stream {
    listeners = new Map()
    constructor(url) { this.url = url; streams.push(this) }
    addEventListener(name, fn) { this.listeners.set(name, fn) }
    close() { this.closed = true }
  }
  const document = {
    hidden: false,
    addEventListener(name, fn) { events.set(name, fn) },
    removeEventListener(name) { events.delete(name) },
  }
  const source = ts.transpileModule(readFileSync('src/hooks.ts', 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText
  // A fresh module for each page: the stream count (B27) belongs to the page.
  const load = (protocol = 'https:', nextHopProtocol = 'h2') => {
    const output = { exports: {} }
    runInNewContext(source, {
      exports: output.exports,
      require: name => name === 'react' ? react : { errorText: error => error.message, normalizeBridge: value => value },
      document, window: windowMock, EventSource: Stream, AbortController,
      location: { protocol }, performance: { getEntriesByType: () => [{ nextHopProtocol }] },
      Date: { now: () => clock },
      setTimeout(fn) { timers.set(++nextTimer, fn); return nextTimer },
      clearTimeout(id) { timers.delete(id) },
    })
    return output
  }
  const windowMock = { EventSource: Stream }
  const output = load()
  const flush = async () => { for (let n = 0; n < 8; n++) await Promise.resolve() }
  const tick = async () => {
    clock += 1500
    const [id, fn] = timers.entries().next().value
    timers.delete(id); await fn(); await flush()
  }
  const hook = output.exports.usePolling(async signal => {
    calls++; signals.push(signal)
    if (fail) throw new Error('offline')
    return { messages: [], source: 'poll' }
  }, 1500, 'stream?session=%251&preview=0')
  cleanup = effect(); await flush()
  assert.equal(calls, 1)
  assert.equal(streams[0].url, '/mobile/api/stream?session=%251&preview=0')
  streams[0].onmessage({ data: '{"messages":[],"source":"stream"}' })
  assert.equal(states.at(-3).source, 'stream')
  assert.equal(signals[0].aborted, true)
  await tick(); assert.equal(calls, 1, 'healthy SSE stops polls')
  streams[0].listeners.get('idle')(); await tick(); assert.equal(calls, 1)
  streams[0].onerror(); fail = true
  await tick(); assert.equal(states.at(-2), 'offline', 'failed fallback drives reconnect banner')
  fail = false
  await tick(); assert.equal(states.at(-2), ''); assert.equal(states.at(-3).source, 'poll')
  streams[0].onmessage({ data: '{"messages":[],"source":"reconnected"}' })
  const before = calls; await tick(); assert.equal(calls, before)
  streams[0].listeners.get('unavailable')(); streams[0].listeners.get('idle')()
  await tick(); assert.equal(calls, before + 1, 'idle must not hide an unavailable stream')
  document.hidden = true; events.get('visibilitychange')(); await flush()
  assert.equal(streams[0].closed, true); assert.equal(timers.size, 0)
  document.hidden = false; events.get('visibilitychange')(); await flush()
  assert.equal(streams.length, 2)
  streams[1].onmessage({ data: '{"messages":[]}' })
  clock += 26000; await tick()
  assert.equal(streams[1].closed, true, 'stalled streams reconnect and poll')
  assert.equal(streams.length, 3)
  await hook.refresh(); assert.equal(states.at(-2), '')
  cleanup(); assert.equal(streams[2].closed, true); assert.equal(timers.size, 0); assert.equal(events.size, 0)
  // B63: fetch first, then open the stream with the version on screen; `same` keeps the stream live without a poll.
  let release
  output.exports.usePolling(async signal => { calls++; signals.push(signal); await new Promise(resolve => { release = resolve }); return { version: 'v1' } }, 1500,
    shown => `stream?session=%252${shown?.version ? `&have=${shown.version}` : ''}`, { version: 'v0' })
  let opened = streams.length, before63 = calls
  cleanup = effect(); await flush()
  assert.equal(calls, before63 + 1); assert.equal(streams.length, opened, 'no stream while the first fetch is on the wire')
  release(); await flush()
  assert.equal(streams.length, opened + 1); assert.equal(streams[opened].url, '/mobile/api/stream?session=%252&have=v1')
  streams[opened].listeners.get('same')({ data: '{"version":"v1"}' })
  await tick(); assert.equal(calls, before63 + 1, 'same proves the stream is live: no poll')
  streams[opened].onmessage({ data: '{"version":"v2"}' }); assert.equal(states.at(-3).version, 'v2')
  // EventSource reconnects with its first URL (have=v1) while the screen shows v2: that `same` must not count.
  streams[opened].listeners.get('same')({ data: '{"version":"v1"}' })
  assert.equal(streams[opened].closed, true, 'a stale same closes the stream')
  const resync = tick(); await flush()
  assert.equal(calls, before63 + 2, 'and the next tick fetches again'); release(); await resync
  assert.equal(streams.length, opened + 2); assert.equal(streams[opened + 1].url, '/mobile/api/stream?session=%252&have=v1')
  // A fallback poll still on the wire when a valid `same` arrives is aborted, so its failure cannot show an error.
  streams[opened + 1].onerror(); const pending = tick(); await flush()
  assert.equal(calls, before63 + 3); const fallback = signals.at(-1)
  streams[opened + 1].listeners.get('same')({ data: '{"version":"v1"}' })
  assert.equal(fallback.aborted, true, 'valid same aborts the older poll')
  assert.equal(states.at(-2), '', 'valid same clears the error')
  release(); await pending
  cleanup(); assert.equal(streams[opened + 1].closed, true)
  output.exports.usePolling(async () => { calls++; throw new Error('offline') }, 1500, shown => `stream?have=${shown?.version}`, { version: 'v0' })
  opened = streams.length
  cleanup = effect(); await flush()
  assert.equal(streams[opened].url, '/mobile/api/stream?have=v0', 'a failed fetch still opens the stream with the data on screen')
  cleanup()
  console.log('SSE hook B63: stream opens after the fetch with the shown version; same keeps it live')
  // Retry while the poll waits on a stuck request: one new request, the poll joins it, and Retry settles with the answer.
  const waiting = []
  const settled = promise => { const seen = { done: false }; promise.then(() => { seen.done = true }); return seen }
  const slow = output.exports.usePolling(signal => new Promise((resolve, reject) => {
    signal.addEventListener('abort', () => reject(new Error('aborted'))); waiting.push({ resolve, reject, signal })
  }), 1500, 'stream?session=slow')
  const slowError = states.length - 2
  cleanup = effect(); await flush()
  assert.equal(waiting.length, 1)
  const retry = settled(slow.refresh()); await flush()
  assert.equal(waiting[0].signal.aborted, true, 'Retry replaces the stuck request')
  assert.equal(waiting.length, 2); assert.equal(timers.size, 0, 'the poll waits for Retry and does not schedule a request that cancels it')
  assert.equal(retry.done, false)
  waiting[1].reject(new Error('no answer')); await flush()
  assert.equal(retry.done, true); assert.equal(states[slowError], 'no answer'); assert.equal(timers.size, 1)
  // Retry between two polls: the next poll joins it too.
  const between = settled(slow.refresh()); await flush()
  const joined = tick(); await flush()
  assert.equal(waiting.length, 3, 'the poll sends no second request'); assert.equal(waiting[2].signal.aborted, false)
  assert.equal(between.done, false)
  waiting[2].resolve({ version: 'v1' }); await joined
  assert.equal(between.done, true); assert.equal(states[slowError], '')
  // A replaced Retry settles with the newer request, not before it.
  const first = settled(slow.refresh()), second = settled(slow.refresh()); await flush()
  assert.equal(first.done, false); waiting[4].resolve({ version: 'v2' }); await flush()
  assert.equal(first.done && second.done, true)
  // Hiding the page stops Retry; showing it again starts a new request instead of joining the stopped one.
  const hiddenRetry = settled(slow.refresh()); await flush()
  document.hidden = true; events.get('visibilitychange')(); await flush()
  assert.equal(hiddenRetry.done, true); assert.equal(waiting[5].signal.aborted, true)
  document.hidden = false; events.get('visibilitychange')(); await flush()
  assert.equal(waiting.length, 7)
  cleanup()
  console.log('Retry: a poll joins the running request and never cancels it')
  // B66: a delta that fits the data on screen updates it with no poll; one that does not fit resyncs.
  const { applyDelta } = output.exports
  const plain = value => JSON.parse(JSON.stringify(value))  // objects made inside the vm have another Object prototype
  const base = { version: 'v1', state: 'Idle', earlier: 0, approval: { a: 1 }, messages: [{ id: 0 }, { id: 1 }, { id: 2 }] }
  const slid = applyDelta(base, { base: 'v1', version: 'v2', set: { earlier: 1, state: 'Working' }, unset: ['approval'], messages: { drop: 1, keep: 1, tail: [{ id: 3 }] } })
  assert.deepEqual(plain(slid), { version: 'v2', state: 'Working', earlier: 1, messages: [{ id: 1 }, { id: 3 }] })
  assert.equal(slid.messages[0], base.messages[1], 'kept messages keep their objects')
  assert.equal(base.version, 'v1', 'the shown data is not changed in place')
  assert.equal(applyDelta(base, { base: 'v1', version: 'v3', set: { preview: { text: 'x' } }, unset: [] }).messages, base.messages)
  for (const bad of [
    { base: 'v0', version: 'v2', set: {}, unset: [] },
    { base: 'v1', set: {}, unset: [] },
    { base: 'v1', version: 'v2', set: {}, unset: [], messages: { drop: 2, keep: 2, tail: [] } },
    { base: 'v1', version: 'v2', set: {}, unset: [], messages: { drop: -1, keep: 1, tail: [] } },
    { base: 'v1', version: 'v2', set: {}, unset: [], messages: { drop: 0, keep: 1, tail: null } },
    { base: 'v1', version: 'v2', set: {}, unset: 'approval' },
  ]) assert.equal(applyDelta(base, bad), undefined, JSON.stringify(bad))
  assert.equal(applyDelta(undefined, { base: undefined, version: 'v2' }), undefined)
  assert.equal(applyDelta({ messages: [] }, { base: undefined, version: 'v2' }), undefined, 'no version on screen: no delta')
  const polluted = applyDelta(base, JSON.parse('{"base":"v1","version":"v2","set":{"__proto__":{"evil":1}},"unset":[]}'))
  assert.equal(polluted.evil, undefined); assert.equal({}.evil, undefined)
  let deltaShown = { version: 'd1', messages: [{ id: 1 }, { id: 2 }] }
  output.exports.usePolling(async signal => { calls++; signals.push(signal); return deltaShown }, 1500, shown => `stream?delta=1&have=${shown?.version}`)
  opened = streams.length
  cleanup = effect(); await flush()
  const live = streams[opened]
  assert.equal(live.url, '/mobile/api/stream?delta=1&have=d1')
  live.listeners.get('same')({ data: '{"version":"d1"}' })
  const beforeDelta = calls
  live.listeners.get('delta')({ data: JSON.stringify({ base: 'd1', version: 'd2', set: { state: 'Working' }, unset: [], messages: { drop: 1, keep: 1, tail: [{ id: 3 }] } }) })
  assert.deepEqual(plain(states.at(-3)), { version: 'd2', messages: [{ id: 2 }, { id: 3 }], state: 'Working' })
  live.listeners.get('delta')({ data: JSON.stringify({ base: 'd2', version: 'd3', set: {}, unset: ['state'] }) })
  assert.deepEqual(plain(states.at(-3)), { version: 'd3', messages: [{ id: 2 }, { id: 3 }] }, 'deltas chain on the last applied one')
  await tick(); assert.equal(calls, beforeDelta, 'deltas keep the stream live: no poll')
  live.listeners.get('delta')({ data: JSON.stringify({ base: 'd2', version: 'd4', set: {}, unset: [] }) })
  assert.equal(live.closed, true, 'a delta for another version closes the stream')
  assert.equal(states.at(-3).version, 'd3', 'and does not change the screen')
  deltaShown = { version: 'd5', messages: [] }
  await tick(); assert.equal(calls, beforeDelta + 1, 'the next tick fetches the full data')
  assert.equal(streams.at(-1).url, '/mobile/api/stream?delta=1&have=d5')
  streams.at(-1).listeners.get('delta')({ data: 'not json' })
  assert.equal(streams.at(-1).closed, true, 'a broken delta resyncs too')
  cleanup()
  console.log('SSE hook B66: deltas apply on the shown version, chain, and resync when they do not fit')
  // A fetch may resolve after hide and restore even when its signal was aborted.
  const pendingPolls = []
  output.exports.usePolling(() => new Promise(resolve => pendingPolls.push(resolve)), 1500, 'stream?session=rapid')
  cleanup = effect()
  const oldStreams = streams.length
  for (let i = 0; i < 2; i++) {
    document.hidden = true
    events.get('visibilitychange')()
    pendingPolls[i]({})
    await flush()
    assert.equal(timers.size, 0, 'a hidden page cannot restart polling')
    document.hidden = false
    events.get('visibilitychange')()
  }
  document.hidden = true; events.get('visibilitychange')()
  document.hidden = false; events.get('visibilitychange')()
  pendingPolls[2]({}); await flush()
  assert.equal(streams.length, oldStreams, 'obsolete read cannot open a stream on restore')
  pendingPolls[3]({}); await flush()
  assert.equal(timers.size, 1)
  assert.equal(streams.length, oldStreams + 1)
  cleanup()
  delete windowMock.EventSource
  output.exports.usePolling(async () => { calls++; return {} }, 1500, 'stream?session=unsupported')
  const streamCount = streams.length, callCount = calls
  cleanup = effect(); await flush(); await tick()
  assert.equal(streams.length, streamCount, 'unsupported browsers use polling')
  assert.equal(calls, callCount + 2)
  cleanup(); assert.equal(timers.size, 0)
  console.log('SSE hook: push, fallback, reconnect, idle, visibility, stall and cleanup passed')
  // B27: on HTTP/1.x a page keeps at most 2 streams. A third pane polls, and takes a stream when one closes.
  windowMock.EventSource = Stream
  const runAll = async () => { clock += 1500; const due = [...timers.values()]; timers.clear(); for (const fn of due) await fn(); await flush() }
  for (const [protocol, hop, cap] of [['http:', '', 2], ['https:', 'http/1.1', 2], ['https:', 'h2', 3], ['https:', '', 3]]) {
    const page = load(protocol, hop), stops = [], fetched = [0, 0, 0], first = streams.length
    for (const at of [0, 1, 2]) {
      page.exports.usePolling(async () => { fetched[at]++; return { version: `v${at}` } }, 1500, `stream?session=%25${at}`)
      stops.push(effect()); await flush()
    }
    const label = `${protocol} ${hop || 'no protocol'}`
    assert.equal(streams.length - first, cap, `${label}: ${cap} streams`)
    if (cap === 2) {
      for (const at of [0, 1]) streams[first + at].onmessage({ data: `{"version":"v${at}"}` })
      await runAll(); await runAll()
      assert.deepEqual(fetched, [1, 1, 3], `${label}: the pane with no stream polls; the live ones do not`)
      stops[0](); assert.equal(streams[first].closed, true)
      await runAll()
      assert.equal(streams.length - first, 3, `${label}: a closed stream frees its slot`)
      assert.equal(streams.at(-1).url, '/mobile/api/stream?session=%252')
      streams.at(-1).close(); streams.at(-1).readyState = 2  // the browser gave up on it (an error reply)
      stops.push(stops[0]); stops[0] = () => {}
      page.exports.usePolling(async () => ({}), 1500, 'stream?session=%253'); stops.push(effect()); await flush()
      assert.equal(streams.at(-1).url, '/mobile/api/stream?session=%253', `${label}: a stream closed by the browser frees its slot`)
    }
    for (const stop of stops) stop()
    assert.equal(timers.size, 0)
  }
  console.log('SSE hook B27: at most 2 streams per page on HTTP/1.x; others poll and take a freed slot')
}
main().catch(error => { console.error(error); process.exitCode = 1 })
