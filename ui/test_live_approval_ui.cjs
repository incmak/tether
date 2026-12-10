// The real Live component and Friday client, with a fixture data channel and approval API.
const assert = require('node:assert/strict')
const { existsSync } = require('node:fs')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser } = require('./browser_test_helper.cjs')

const entry = `
import { createRoot } from 'react-dom/client'
import { request } from './api'
import { Live } from './Live'

const root = createRoot(document.getElementById('root'))
window.updatePane = pane => {
  root.render(<><output data-thread={pane.thread} data-approval={pane.approval.id} />
    <Live api={request} panes={[pane]} sessions={[]} visibleSidebarTab={() => true}
      home={{ needs: [], working: [], done: [] }} selected={pane} attention={{ asks: [], count: 0, done: [] }}
      commands={[]} acts onShowPane={() => null} onShowSession={() => ({ pane: pane.id })} onClose={() => {}} />
  </>)
}
window.updatePane(window.initialPane)
`
const mocks = {
  '@pipecat-ai/client-js': `
    export class PipecatClient {
      constructor({ transport, callbacks }) {
        const tools = new Map()
        this.tools = tools
        window.friday = {
          sent: [],
          connect: peer => { transport.pc_id = peer; transport.dc = { readyState: 'open' } },
          declare: peer => callbacks.onServerMessage({ t: 'approval_binding', d: { peer } }),
          answer: args => tools.get('answer_approval')({ arguments: args }),
        }
      }
      async initDevices() {}
      async connect() { window.friday.connect('peer-1') }
      async disconnect() {}
      registerFunctionCallHandler(name, handler) { this.tools.set(name, handler) }
      sendClientMessage(t, d) { window.friday.sent.push(structuredClone({ t, d })) }
    }
  `,
  '@pipecat-ai/small-webrtc-transport': 'export class SmallWebRTCTransport {}',
  './deviceVoice': 'export class DeviceVoice { async open() {} close() {} stop() {} }',
}
const origin = 'http://fixture.invalid'
const pane = {
  id: '%41', pane_name: 'Docs', tmux_session: '$1', label: 'example:0.1', agent: 'codex',
  dir: '/srv/example', state: 'Approval', thread: 'original-thread', writable: true,
  approval: { id: 'proof', text_id: 'proof-text', text: 'Publish the proof?', actionable: true, options: [
    { id: '1', text: 'Yes' }, { id: '2', text: 'No' },
  ] },
}
const unbound = { error: 'Friday could not check which request you meant. Nothing was decided.' }
const changed = { error: 'The request in Docs changed after I asked. Nothing was decided.' }

async function exercise(browser, code, width) {
  const context = await browser.newContext({ viewport: { width, height: 844 }, serviceWorkers: 'block' })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  const writes = []
  try {
    await page.route('**/*', route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      switch (url.pathname) {
        case '/': return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="root"></div>' })
        case '/mobile/api/live/agent': return route.fulfill({ json: { ok: true } })
        case '/mobile/api/friday-notes': return route.fulfill({ json: { topics: [] } })
        case '/mobile/api/approval':
          assert.equal(request.method(), 'POST')
          writes.push(request.postDataJSON())
          return route.fulfill({ json: { ok: true } })
        default: return route.fulfill({ status: 404 })
      }
    })
    await page.goto(origin)
    await page.evaluate(pane => { window.initialPane = pane }, pane)
    await page.addScriptTag({ content: code })
    const stateWith = async (text, ticket) => {
      const state = await page.waitForFunction(({ text, ticket }) => window.friday?.sent.find(({ t, d }) =>
        t === 'state' && d.needs.some(item => item.needs === text) &&
        (!ticket || d.approvals?.some(item => item.ticket === ticket))),
      { text, ticket }).catch(cause => {
        throw new Error(`Live did not send state for "${text}"${ticket ? ` with ticket ${ticket}` : ''}`, { cause })
      })
      return (await state.jsonValue()).d
    }
    const declare = peer => page.evaluate(peer => window.friday.declare(peer), peer)
    const answer = (ticket, decision = 'approve') => page.evaluate(args => window.friday.answer(args), {
      chat: 'Docs', decision, ...(ticket && { pane: pane.id, ticket }),
    })
    const update = async next => {
      await page.evaluate(pane => window.updatePane(pane), next)
      await page.waitForFunction(({ thread, approval }) => {
        const committed = document.querySelector('output').dataset
        return committed.thread === thread && committed.approval === approval.id
      }, next)
    }

    const first = await stateWith(pane.approval.text)
    assert.equal(Object.hasOwn(first, 'approvals'), false, 'An undeclared connection must never receive tickets')
    assert.deepEqual(await answer(), unbound)
    assert.deepEqual(await answer('proof:1'), unbound, 'A matching ticket needs a declaration from the current peer')
    assert.deepEqual(writes, [])
    await declare('peer-1')
    const initial = await stateWith(pane.approval.text, 'proof:1')
    assert.deepEqual(initial.approvals, [{ chat: 'Docs', pane: pane.id, ticket: 'proof:1' }])

    const revised = { ...pane, approval: { ...pane.approval, id: 'revised' } }
    await update(revised)
    const next = await stateWith(revised.approval.text, 'revised:2')
    assert.deepEqual(next.approvals, [{ chat: 'Docs', pane: pane.id, ticket: 'revised:2' }])
    assert.deepEqual(await answer('proof:1'), changed, 'A new instance of the same text needs a new ticket')
    assert.deepEqual(writes, [])
    assert.deepEqual(await answer('revised:2'), { ok: true, chat: 'Docs', decision: 'approve' })
    assert.deepEqual(writes, [{ session: pane.id, thread: pane.thread, approval: 'revised', choice: '1' }])

    await update({ ...revised, thread: 'new-thread' })
    assert.deepEqual(await answer('revised:2'), changed, 'The same prompt in a new thread needs new consent')
    assert.equal(writes.length, 1)
    await stateWith(revised.approval.text, 'revised:3')

    await page.evaluate(() => window.friday.connect('peer-2'))
    await declare('peer-1')
    assert.deepEqual(await answer('revised:3', 'deny'), unbound)
    assert.equal(writes.length, 1)
    const reconnected = { ...revised, thread: 'new-thread', approval: { ...pane.approval, text_id: 'another-proof-text', text: 'Publish another proof?' } }
    await update(reconnected)
    assert.equal(Object.hasOwn(await stateWith(reconnected.approval.text), 'approvals'), false)
    await declare('peer-2')
    await stateWith(reconnected.approval.text, 'proof:4')
    assert.deepEqual(await answer('proof:4', 'deny'), { ok: true, chat: 'Docs', decision: 'deny' })
    assert.deepEqual(writes.slice(1), [{ session: pane.id, thread: 'new-thread', approval: 'proof', choice: '2' }])
    console.log(`Live approval binding, pane updates, thread changes, and reconnect passed at ${width}px`)
  } finally {
    await context.close()
  }
}

async function main() {
  const { outputFiles: [code] } = await esbuild.build({
    stdin: { contents: entry, sourcefile: 'live-approval-harness.tsx', loader: 'tsx', resolveDir: path.join(__dirname, 'src') },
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
