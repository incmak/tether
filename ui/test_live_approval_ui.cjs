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
  ], answers: { approve: 1, reject: 2 } },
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
    // The real Live styles, so the window-size rules apply (B1391 r3: the hint of a card with no button).
    await page.addStyleTag({ path: path.join(__dirname, 'src', 'Live.css') })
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
    // The approval route records the write before it answers, so the response means the write is in `writes`.
    const tapped = async locator => { await Promise.all([page.waitForResponse('**/mobile/api/approval'), locator.click()]) }
    const ticketFor = async id => {
      const state = await page.waitForFunction(id => window.friday?.sent.findLast(({ t, d }) =>
        t === 'state' && d.approvals?.some(item => item.ticket.startsWith(`${id}:`))), id)
      return (await state.jsonValue()).d.approvals.find(item => item.ticket.startsWith(`${id}:`)).ticket
    }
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

    // B1391 r1 #5: Antigravity's "Run this command?" card. Approve never answers the No row and never says Approved for a
    // No; a card that must be read whole shows every row and takes Approve only by a tap on the card.
    const command = 'Command\n\nRequesting permission for:\n   curl --version\n\nRun this command?'
    const agy = { ...pane, agent: 'antigravity', thread: 'agy-thread', approval: { id: 'agy-run', text_id: 'agy-run-text', text: command,
      actionable: true, showWhole: true, options: [{ id: '1', text: 'Yes, run command' }, { id: '2', text: 'No, cancel' }],
      answers: { approve: 1, reject: 2 } } }
    await update(agy)
    const ticket = await ticketFor('agy-run')
    const box = page.locator('.live-approval')
    assert.equal(await box.locator('.live-whole').textContent(), command, 'the whole command, every row')
    assert.match((await answer(ticket)).error, /Read the whole request on the card/, 'Friday cannot approve it')
    assert.equal(writes.length, 2)
    await tapped(box.locator('.live-approve'))
    assert.equal(writes.length, 3)
    assert.deepEqual(writes[2], { session: pane.id, thread: 'agy-thread', approval: 'agy-run', choice: '1' })

    const noOnly = { ...agy, approval: { ...agy.approval, id: 'agy-no', options: [{ id: '2', text: 'No, cancel' }],
      answers: { approve: null, reject: 2 } } }
    await update(noOnly)
    const noTicket = await ticketFor('agy-no')
    assert.equal(await box.locator('.live-approve').count(), 0, 'a No-only card has no Approve button')
    assert.equal(await box.locator('.live-deny').count(), 1)
    assert.equal(await box.locator('small').textContent(), 'Say deny, or tap.', 'the hint names only the Deny button')
    assert.match((await answer(noTicket)).error, /Read the whole request|has no Approve/, 'Approve never answers the No row')
    assert.equal(writes.length, 3)
    assert.deepEqual(await answer(noTicket, 'deny'), { ok: true, chat: 'Docs', decision: 'deny' })
    assert.deepEqual(writes[3], { session: pane.id, thread: 'agy-thread', approval: 'agy-no', choice: '2' })
    console.log(`Live: the agy command card shows every row, Approve is a tap, and a No-only card has no Approve at ${width}px`)

    // B1391 r2 #3, for every agent: Approve only on a Yes row that the server names as Approve, Deny only on a No row
    // that the server names as reject, and no button on a card the server cannot answer.
    const buttons = async () => [await box.locator('.live-deny').count(), await box.locator('.live-approve').count()]
    const codexRows = (id, first, approve, reject) => ({ ...pane, thread: 'codex-thread', approval: { id, text_id: `${id}-text`,
      text: 'Would you like to run the following command?\n\n$ touch canary.txt', actionable: true, options: [
        { id: '1', text: first }, { id: '2', text: 'Yes, proceed (y)' }, { id: '3', text: 'No, and tell Codex what to do differently (esc)' },
      ], answers: { approve, reject } } })
    for (const [id, first] of [['codex-cancel', 'Cancel'], ['codex-reject', 'Reject']]) {
      await update(codexRows(id, first, 2, 3))
      const ticket = await ticketFor(id)
      assert.deepEqual(await buttons(), [1, 1], `${first} first, Yes second: Deny and Approve`)
      const before = writes.length
      await tapped(box.locator('.live-approve'))
      assert.deepEqual(writes[before], { session: pane.id, thread: 'codex-thread', approval: id, choice: '2' },
        `Approve answers the Yes row, never ${first}`)
      assert.deepEqual(await answer(ticket), { ok: true, chat: 'Docs', decision: 'approve' })
      assert.equal(writes[before + 1].choice, '2', 'Friday Approve answers the Yes row')
      await tapped(box.locator('.live-deny'))
      assert.equal(writes[before + 2].choice, '3', `Deny answers the No row, never ${first}`)
    }
    // The server names a row that is not an explicit Yes or No (a renamed row): no button, voice and Friday refuse.
    await update(codexRows('codex-renamed', 'Cancel', 1, 1))
    const renamed = await ticketFor('codex-renamed')
    assert.deepEqual(await buttons(), [0, 0], 'a server Approve on a Cancel row is no Approve')
    const quiet = writes.length
    assert.match((await answer(renamed)).error, /has no Approve/)
    assert.match((await answer(renamed, 'deny')).error, /has no Deny/)
    assert.equal(writes.length, quiet)
    // An agy chooser whose footer Tether does not know: the server names no row, so Live shows no button.
    await update({ ...agy, approval: { ...agy.approval, id: 'agy-unknown', showWhole: false,
      options: [{ id: '1', text: 'Yes, run command' }, { id: '2', text: 'No, cancel' }], answers: { approve: null, reject: null } } })
    assert.deepEqual(await buttons(), [0, 0], 'an unknown agy footer has no button')
    assert.match(await box.locator('small').textContent(), /Answer it in the tab/)
    // Read-only cards (actionable false) with Yes and No rows the server would otherwise name: no button for any agent.
    for (const agent of ['claude', 'codex', 'antigravity']) {
      await update({ ...pane, agent, thread: `${agent}-read-only`, approval: { id: `${agent}-read-only`, text_id: `${agent}-ro`,
        text: 'Allow this change?', actionable: false, options: [{ id: '1', text: 'Yes' }, { id: '2', text: 'No' }],
        answers: { approve: 1, reject: 2 } } })
      assert.deepEqual(await buttons(), [0, 0], `a read-only ${agent} card has no button`)
      assert.equal(await box.locator('small').textContent(), 'Answer it in the tab.')
      assert.ok(await box.locator('small').isVisible(), 'a card with no button shows its hint')
    }
    assert.equal(writes.length, quiet)
    // A short window hides the hint beside buttons (Live.css container query), but a card with no button keeps it: it is
    // the only direction the card gives.
    const shortWindow = height => page.evaluate(value => { document.querySelector('.live').style.height = value }, height)
    // Live sets the window height inline; put it back after, or the window collapses for the checks that follow.
    const height = await page.evaluate(() => document.querySelector('.live').style.height)
    await shortWindow('420px')
    assert.equal(await box.locator('small').evaluate(node => getComputedStyle(node).display === 'none'), false,
      'a card with no button shows its hint in a short window')
    await shortWindow(height)
    console.log(`Live: Approve and Deny only on server-named Yes and No rows of an actionable card, every agent, at ${width}px`)

    // B1360: agy's "Allow calling this tool?" card. The server offers rows 1 and 4 only; Deny answers row 4, Approve is
    // a tap on the card, and Friday cannot approve it.
    const mcpText = 'MCP tool: tetherprobe/noop\n\nAllow calling this tool?'
    await update({ ...agy, thread: 'agy-mcp-thread', approval: { id: 'agy-mcp', text_id: 'agy-mcp-text', text: mcpText,
      actionable: true, showWhole: true, options: [{ id: '1', text: 'Yes, allow tool call' }, { id: '4', text: 'No, deny tool call' }],
      answers: { approve: 1, reject: 4 } } })
    const mcpTicket = await ticketFor('agy-mcp')
    assert.equal(await box.locator('.live-whole').textContent(), mcpText)
    assert.deepEqual(await buttons(), [1, 1], 'Deny and Approve on a verified MCP card')
    const mcpBefore = writes.length
    assert.match((await answer(mcpTicket)).error, /Read the whole request on the card/, 'Friday cannot allow an MCP call')
    assert.equal(writes.length, mcpBefore)
    assert.deepEqual(await answer(mcpTicket, 'deny'), { ok: true, chat: 'Docs', decision: 'deny' })
    assert.deepEqual(writes[mcpBefore], { session: pane.id, thread: 'agy-mcp-thread', approval: 'agy-mcp', choice: '4' },
      'Deny answers row 4, never a standing-permission row')
    // The next tool call asks again with a new id: Approve is a tap on row 1.
    await update({ ...agy, thread: 'agy-mcp-thread', approval: { id: 'agy-mcp-2', text_id: 'agy-mcp-text-2', text: mcpText,
      actionable: true, showWhole: true, options: [{ id: '1', text: 'Yes, allow tool call' }, { id: '4', text: 'No, deny tool call' }],
      answers: { approve: 1, reject: 4 } } })
    await ticketFor('agy-mcp-2')
    await tapped(box.locator('.live-approve'))
    assert.deepEqual(writes[mcpBefore + 1], { session: pane.id, thread: 'agy-mcp-thread', approval: 'agy-mcp-2', choice: '1' })
    console.log(`Live: the agy MCP card: Friday cannot allow, Deny is row 4, Approve is a tap on row 1, at ${width}px`)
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
