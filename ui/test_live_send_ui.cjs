// Drive the real Live tools through Friday's registered handlers. All writes stay in the fixture.
const assert = require('node:assert/strict')
const { existsSync } = require('node:fs')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser } = require('./browser_test_helper.cjs')

const entry = `
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'
import { request } from './api'
import { Live } from './Live'

const root = createRoot(document.getElementById('root'))
window.updatePanes = panes => flushSync(() => root.render(
  <Live api={request} panes={panes} sessions={[]} visibleSidebarTab={() => true}
    home={{ needs: [], working: [], done: [] }} selected={panes[0]} attention={{ asks: [], count: 0, done: [] }}
    commands={[]} acts onShowPane={() => null} onShowSession={() => ({})} onClose={() => {}} />
))
window.updatePanes(window.initialPanes)
`
const mocks = {
  '@pipecat-ai/client-js': `
    export class PipecatClient {
      constructor({ transport }) {
        this.tools = new Map()
        this.transport = transport
      }
      async initDevices() {}
      async connect() {
        this.transport.dc = { readyState: 'open' }
        window.fridaySend = (name, args) => this.tools.get(name)({ arguments: args })
      }
      async disconnect() {}
      registerFunctionCallHandler(name, handler) { this.tools.set(name, handler) }
      sendClientMessage(t, d) { (window.fridaySent ??= []).push({ t, d }) }
    }
  `,
  '@pipecat-ai/small-webrtc-transport': 'export class SmallWebRTCTransport {}',
  './deviceVoice': 'export class DeviceVoice { async open() {} close() {} stop() {} }',
}
const origin = 'http://fixture.invalid'
const pane = {
  id: '%41', pane_name: 'Docs Later', tmux_session: '$1', label: 'example:0.1', agent: 'codex',
  dir: '/srv/example', state: 'Idle', thread: 'bound-thread', writable: true,
}
const archive = { ...pane, id: '%42', pane_name: 'Docs Later Archive', thread: 'archive-thread' }
const twin = { ...archive, pane_name: 'Docs Later' }
const antigravity = { ...pane, id: '%43', pane_name: 'Gravity', agent: 'antigravity', thread: 'gravity-thread' }
const claude = { ...pane, id: '%44', pane_name: 'Claude tab', agent: 'claude', thread: 'claude-thread', holdEpoch: 'fixture:3' }
const holdError = 'Claude is applying the answer. Wait a moment, then try again.'
const send = { chat: 'Docs Later', pane: '%41', thread: 'bound-thread', prompt: 'Check the docs.' }
const changed = { error: 'Docs Later changed after I read it back. Nothing was sent.' }
const unbound = { error: 'This send has no confirmed chat. Nothing was sent.' }
const message = { path: '/mobile/api/message', body: {
  session: '%41', thread: 'bound-thread', message: 'Check the docs.',
} }
const submitted = { ok: true, chat: 'Docs Later', delivery: 'submitted' }

async function exercise(browser, code, width) {
  const context = await browser.newContext({ viewport: { width, height: 844 }, serviceWorkers: 'block' })
  try {
    const page = await context.newPage()
    page.setDefaultTimeout(5000)
    const writes = []
    let unconfirmed = false, refuseClaim = '', messageFails = null
    await page.route('**/*', route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (request.method() === 'POST') {
        const sent = request.postDataJSON()
        if (url.pathname === '/mobile/api/message') {
          assert.equal(typeof sent.send, 'string', 'Each send has an id')
          delete sent.send
        }
        writes.push({ path: url.pathname, body: sent })
      }
      switch (url.pathname) {
        case '/': return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="root"></div>' })
        case '/mobile/api/live/agent': return route.fulfill({ json: { ok: true } })
        case '/mobile/api/friday-notes': return route.fulfill({ json: { topics: [] } })
        case '/mobile/api/chat': return route.fulfill({ json: { thread: 'thread-from-chat-read', messages: [] } })
        case '/mobile/api/projects/backlog': return route.fulfill({ json: { text: '- [ ] Review docs #B12' } })
        case '/mobile/api/message':
          if (request.postDataJSON().session === claude.id) {
            return route.fulfill({ status: 409, json: { hold: true, error: holdError } })
          }
          if (messageFails) return route.fulfill({ status: 503, json: messageFails })
          if (unconfirmed) return route.fulfill({ status: 503, json: { code: 'delivery-unconfirmed', draft: false, error: 'Delivery is unconfirmed.' } })
          return route.fulfill({ json: { ok: true } })
        case '/mobile/api/projects/backlog-claim':
          assert.equal(request.method(), 'POST')
          if (refuseClaim) return route.fulfill({ status: 400, json: { error: refuseClaim } })
          return route.fulfill({ json: request.postDataJSON().claim ? {} : { claim: '- Doing: claim', previous: [] } })
        default: return route.fulfill({ status: 404 })
      }
    })
    await page.goto(origin)
    await page.evaluate(panes => { window.initialPanes = panes }, [pane])
    await page.addScriptTag({ content: code })
    await page.waitForFunction(() => typeof window.fridaySend === 'function')
    const update = panes => page.evaluate(panes => window.updatePanes(panes), panes)
    const call = (name, args) => page.evaluate(({ name, args }) => window.fridaySend(name, args), { name, args })

    assert.deepEqual(await call('send_to_chat', send), submitted)
    assert.deepEqual(writes.splice(0), [message], 'A chat read cannot replace the bound thread')

    for (const [label, panes, args, error] of [
      ['changed thread', [{ ...pane, thread: 'new-thread' }], send, changed],
      ['closed pane with an archive still open', [archive], send, changed],
      ['missing pane binding', [pane], { ...send, pane: undefined }, unbound],
      ['missing thread binding', [pane], { ...send, thread: undefined }, unbound],
    ]) {
      await update(panes)
      const result = await call('send_to_chat', args)
      assert.deepEqual(writes, [], `${label}: nothing is written`)
      assert.deepEqual(result, error, label)
    }

    for (const other of [archive, twin]) {
      await update([other, pane])
      assert.deepEqual(await call('send_to_chat', send), submitted)
      assert.deepEqual(writes.splice(0), [message], `${other.pane_name}: only the bound pane receives the send`)
    }

    const backlog = { chat: send.chat, pane: send.pane, thread: send.thread, item: 'B12' }
    assert.deepEqual(await call('backlog_send', backlog), { ...submitted, item: 'B12' })
    const who = 'codex · pane %41 · chat bound-thread', claimPath = '/mobile/api/projects/backlog-claim'
    const claimed = { path: claimPath, body: { item: 'B12', who, expect: '' } }
    assert.deepEqual(writes.splice(0), [
      claimed,
      { path: '/mobile/api/message', body: { session: '%41', thread: 'bound-thread', message:
        'Backlog item B12: Review docs\n\nWhen it is finished, mark B12 done in the backlog with what you did.' } },
      { path: claimPath, body: { item: 'B12', claim: '- Doing: claim', who } },
    ], 'B1489: the item is claimed before the message, then names the bound thread')

    refuseClaim = 'B12 waits on B2, which is not done. Nothing was sent.'
    assert.deepEqual(await call('backlog_send', backlog), { error: refuseClaim })
    assert.deepEqual(writes.splice(0), [claimed], 'A refused claim sends no message')
    refuseClaim = ''

    await update([pane, antigravity])
    assert.deepEqual(await call('backlog_send', { ...backlog, chat: 'Gravity', pane: '%43', thread: 'gravity-thread' }),
      { error: 'No Claude or Codex chat called Gravity.' })
    assert.deepEqual(writes, [], 'A bound Antigravity pane receives no backlog write')

    await update([pane, claude])
    const claudeBinding = { chat: claude.pane_name, pane: claude.id, thread: claude.thread }
    for (const [tool, args] of [['send_to_chat', send], ['backlog_send', backlog]]) {
      assert.deepEqual(await call(tool, { ...args, ...claudeBinding }), { error: holdError })
      const write = writes[tool === 'backlog_send' ? 1 : 0]
      if (tool === 'backlog_send') {
        assert.deepEqual(writes.map(entry => entry.body.previous ?? null), [null, null, []], 'A refused send releases the claim')
      } else assert.equal(writes.length, 1)
      assert.equal(write.path, '/mobile/api/message')
      assert.equal(write.body.session, claude.id)
      assert.equal(write.body.thread, claude.thread)
      assert.equal(write.body.holdEpoch, claude.holdEpoch)
      writes.length = 0
    }

    // B1489: a failed send gives the claim back only when nothing can have reached the chat.
    for (const [failure, released] of [
      [{ error: 'Could not confirm delivery. Check the terminal before retrying.', draft: false }, false],
      [{ error: 'Delivery unknown.', delivery: 'unknown' }, false],
      [{ error: 'The draft differs.', draft: false, code: 'draft-unverified' }, false],
      [{ error: 'The chat has an unsent draft.', draft: true }, true],
    ]) {
      messageFails = failure
      await call('backlog_send', backlog).catch(() => null)
      assert.equal(writes.splice(0).some(entry => entry.body.previous), released, failure.error)
    }
    messageFails = null

    // B356: confirm_token + op_id + backlog_item are forwarded intact on authorized Friday writes.
    await update([pane])
    assert.deepEqual(
      await call('send_to_chat', { ...send, confirm_token: 'v1.n.1.s', op_id: 'op_1234567890abcdef' }),
      submitted,
    )
    assert.deepEqual(writes.splice(0), [{
      path: '/mobile/api/message',
      body: {
        session: '%41', thread: 'bound-thread', message: 'Check the docs.',
        confirm_token: 'v1.n.1.s', op_id: 'op_1234567890abcdef',
      },
    }], 'Authorized send_to_chat forwards confirm_token and op_id')

    // B1657: an Enter without a record is not a failure. Friday must not offer to send it again.
    unconfirmed = true
    const note = 'Not confirmed yet. Do not send it again. Check the chat first.'
    assert.deepEqual(await call('send_to_chat', send), { ...submitted, delivery: 'unconfirmed', note })
    assert.deepEqual(await call('backlog_send', backlog), { ...submitted, item: 'B12', delivery: 'unconfirmed', note })
    unconfirmed = false
    writes.length = 0

    // B354: typing inside Friday sends a text turn into the same active conversation and renders it.
    await page.fill('#live-type-input', 'What is running?')
    await page.click('.live-type-send')
    await page.waitForFunction(() => (window.fridaySent || []).some(m => m.t === 'text' && m.d?.text === 'What is running?'))
    assert.equal(await page.locator('.live-said').textContent(), 'What is running?')
    assert.equal(await page.inputValue('#live-type-input'), '')

    console.log(`Live send binding, B356 auth forwarding, and B354 typed turns passed at ${width}px`)
  } finally {
    await context.close()
  }
}

async function main() {
  const { outputFiles: [code] } = await esbuild.build({
    stdin: { contents: entry, sourcefile: 'live-send-harness.tsx', loader: 'tsx', resolveDir: path.join(__dirname, 'src') },
    bundle: true, write: false, format: 'iife', jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"production"' },
    loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty' },
    plugins: [{
      name: 'mock-friday-transport',
      setup(build) {
        build.onResolve({ filter: /^(?:@pipecat-ai\/(?:client-js|small-webrtc-transport)|\.\/deviceVoice)$/ },
          args => ({ path: args.path, namespace: 'friday-fixture' }))
        // Resolve the exact case for pairs such as reminders.ts and Reminders.tsx.
        build.onResolve({ filter: /^\.\.?\// }, ({ resolveDir, path: name }) => {
          const source = ['.ts', '.tsx'].map(ext => path.resolve(resolveDir, name + ext)).find(existsSync)
          if (source) return { path: source }
        })
        build.onLoad({ filter: /.*/, namespace: 'friday-fixture' }, args => ({ contents: mocks[args.path] }))
      },
    }],
  })
  const browser = await getBrowser({ local: true })
  try {
    for (const width of [320, 1280]) await exercise(browser, code.text, width)
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
