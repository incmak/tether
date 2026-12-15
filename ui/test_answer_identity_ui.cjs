// B1473: real Chromium test reproducing held Space / pointer across A->B replacement at 320 and 1280 px.
// Mocked writes only: no real terminals.
const assert = require('node:assert/strict')
const { existsSync, readFileSync } = require('node:fs')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser } = require('./browser_test_helper.cjs')
const serverDir = path.resolve(__dirname, '../server')

const entry = `
import { createRoot } from 'react-dom/client'
import { request } from './api'
import { Inbox } from './Inbox'
import { Home } from './Home'
import { WaitingPanel } from './LayoutPanels'
import { Live } from './Live'
import { agentBrowserItems } from './AgentBrowser'
import { inboxItems } from './needs'
import { homeGroups } from './homeGroups'
import { ChoiceDock } from './Dock'
import { TaskNeeds } from './TaskNeeds'

const root = createRoot(document.getElementById('root'))
window.opened = []
window.dockChosen = []
window.renderSurface = state => {
  const { surface, panes, asks = [], signedRequests = [], stamp } = state
  const sessions = [{ id: '$1', name: 'Work', panes }]
  let body = null
  if (surface === 'inbox') {
    const items = inboxItems(panes, {}, undefined, asks)
    body = <Inbox api={request} items={items} sessions={sessions} open onToggle={() => {}} onOpen={pane => window.opened.push(pane.id)} onUpdate={() => {}} />
  } else if (surface === 'home') {
    const groups = homeGroups(panes, sessions, {}, undefined, asks)
    body = <Home api={request} groups={groups} sessions={sessions} hasAgents loaded loading={false} error="" onRetry={() => {}} onOpen={pane => window.opened.push(pane.id)} onMarkRead={() => {}} onUpdate={() => {}} onNew={() => {}} onMenu={() => {}} />
  } else if (surface === 'waiting') {
    const groups = homeGroups(panes, sessions, {}, undefined, asks)
    body = <WaitingPanel api={request} cards={groups.needs} onOpen={pane => window.opened.push(pane.id)} onUpdate={() => {}} />
  } else if (surface === 'live') {
    body = <Live api={request} panes={panes} sessions={sessions} visibleSidebarTab={() => true}
      home={{ needs: [], working: [], done: [] }} selected={panes[0]} attention={{ asks: [], count: 0, done: [] }}
      commands={[]} acts onShowPane={() => null} onShowSession={() => ({ pane: panes[0].id })} onClose={() => {}} />
  } else if (surface === 'dock') {
    const approval = panes[0].approval
    const attention = panes[0].attention ?? null
    const dockKey = approval?.id ?? attention?.menu_verified ?? attention?.id ?? 'choice'
    body = <ChoiceDock key={dockKey} approval={approval} attention={attention} agent="Claude" disabled={false}
      onChoose={async (kind, option, chosenApproval) => {
        window.dockChosen.push({ kind, id: chosenApproval?.id ?? attention?.menu_verified, choice: option.id })
      }} onKey={() => {}} />
  } else if (surface === 'task') {
    const task = { ...panes[0], id: '%1', pane_name: 'Main', state: 'Working', approval: null, attention: null }
    body = <TaskNeeds api={request} task={task} children={panes} onOpen={pane => window.opened.push(pane.id)} onUpdate={() => {}} />
  } else if (surface === 'browser') {
    const browserState = {
      agents: [],
      asks: asks.map(a => ({ id: a.id, pane: a.pane, text: a.text, at: a.at })),
      signed: { browser: 'signed', requests: signedRequests, grants: [], ended: [] },
    }
    const items = agentBrowserItems(request, browserState, panes[0].id)
    body = <div>{items.map(item => <div key={item.id}>{item.content}</div>)}</div>
  }
  root.render(<><output data-stamp={stamp} />{body}</>)
}
`

const mocks = {
  '@pipecat-ai/client-js': `
    export class PipecatClient {
      async initDevices() {}
      async connect() {}
      async disconnect() {}
      registerFunctionCallHandler() {}
      sendClientMessage() {}
    }
  `,
  '@pipecat-ai/small-webrtc-transport': 'export class SmallWebRTCTransport {}',
  './deviceVoice': 'export class DeviceVoice { async open() {} close() {} stop() {} }',
}

const origin = 'http://fixture.invalid'
const REV_A = 'a'.repeat(64)
const REV_B = 'b'.repeat(64)

const approvalPane = (id, text = `Command ${id}`) => ({
  id: '%41', pane_name: 'Work', tmux_session: '$1', label: 'work:0.1', agent: 'antigravity',
  dir: '/srv/work', state: 'Approval', thread: 'thread-1', holdEpoch: 'epoch-1', writable: true, since: 100,
  needs: { kind: 'approval', text },
  approval: {
    id, text_id: `text-${id}`, text, actionable: true,
    options: [{ id: 1, text: 'Yes, allow' }, { id: 3, text: 'No, deny' }],
    answers: { approve: 1, reject: 3 },
  },
})

const menuPane = (revision, question = `Choose ${revision.slice(0, 6)}`) => ({
  id: '%41', pane_name: 'Work', tmux_session: '$1', label: 'work:0.1', agent: 'claude',
  dir: '/srv/work', state: 'Input needed', thread: 'thread-1', holdEpoch: 'epoch-1', writable: true, since: 100,
  needs: { kind: 'question', text: question },
  approval: null,
  attention: {
    reason: 'menu', menu_verified: revision, question,
    options: [{ id: 1, text: 'Option A' }, { id: 2, text: 'Option B' }],
  },
})

const browserPane = () => ({
  id: '%41', pane_name: 'Work', tmux_session: '$1', label: 'work:0.1', agent: 'claude',
  dir: '/srv/work', state: 'Working', thread: 'thread-1', holdEpoch: 'epoch-1', writable: true, since: 100,
  approval: null,
})

const signedReq = (id, reason) => ({
  browser: 'signed', id, pane: '%41', agent: 'claude', reason, minutes: 5, url: 'https://example.invalid', created: 100,
})

async function exercise(browser, code, width) {
  const context = await browser.newContext({ viewport: { width, height: 844 }, serviceWorkers: 'block', hasTouch: true })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  const writes = []
  const cdp = await context.newCDPSession(page)
  try {
    await page.route('**/*', route => {
      const req = route.request()
      const url = new URL(req.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="root"></div>' })
      if (url.pathname === '/mobile/api/live/agent') return route.fulfill({ json: { ok: true } })
      if (url.pathname === '/mobile/api/friday-notes') return route.fulfill({ json: { topics: [] } })
      if (url.pathname === '/mobile/api/reminders') return route.fulfill({ json: { items: [] } })
      if (url.pathname === '/mobile/api/backlog/news') return route.fulfill({ json: { items: [] } })
      if (req.method() === 'POST') {
        writes.push({ path: url.pathname, body: req.postDataJSON() })
        return route.fulfill({ json: { accepted: true, ok: true, browser: 'signed', requests: [], grants: [], ended: [] } })
      }
      return route.fulfill({ json: {} })
    })
    await page.goto(origin)
    await page.addScriptTag({ content: code })

    let seq = 0
    const render = async state => {
      const stamp = `s-${++seq}`
      await page.evaluate(arg => window.renderSurface(arg), { ...state, stamp })
      await page.waitForFunction(expected => document.querySelector('output')?.dataset.stamp === expected, stamp)
    }

    // 1. Inbox: hold Space on Deny for approval A -> replace with approval B -> release Space => 0 writes.
    await render({ surface: 'inbox', panes: [approvalPane('req-A')] })
    await page.locator('.inbox-actions button', { hasText: 'No' }).focus()
    await page.keyboard.down('Space')
    await render({ surface: 'inbox', panes: [approvalPane('req-B')] })
    await page.keyboard.up('Space')
    await page.waitForTimeout(50)
    assert.deepEqual(writes, [], `Inbox held Space on approval A->B must not submit B (${width}px)`)

    // Inbox: hold mouse pointer on Deny for approval B -> replace with approval C -> release mouse => 0 writes.
    const box = await page.locator('.inbox-actions button', { hasText: 'No' }).boundingBox()
    assert.ok(box)
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.down()
    await render({ surface: 'inbox', panes: [approvalPane('req-C')] })
    await page.mouse.up()
    await page.waitForTimeout(50)
    assert.deepEqual(writes, [], `Inbox held pointer on approval B->C must not submit C (${width}px)`)

    // Normal Space press on approval C submits C.
    await page.locator('.inbox-actions button', { hasText: 'No' }).focus()
    await Promise.all([page.waitForResponse('**/mobile/api/approval'), page.keyboard.press('Space')])
    assert.equal(writes.length, 1)
    assert.deepEqual(writes[0], {
      path: '/mobile/api/approval',
      body: { session: '%41', thread: 'thread-1', holdEpoch: 'epoch-1', approval: 'req-C', choice: 3 },
    })

    // 2. Inbox: hold Space on menu option 1 for revision A -> replace with revision B -> release Space => 0 writes.
    writes.length = 0
    await render({ surface: 'inbox', panes: [menuPane(REV_A)] })
    await page.locator('.inbox-actions button', { hasText: 'Option A' }).focus()
    await page.keyboard.down('Space')
    await render({ surface: 'inbox', panes: [menuPane(REV_B)] })
    await page.keyboard.up('Space')
    await page.waitForTimeout(50)
    assert.deepEqual(writes, [], `Inbox held Space on menu rev A->B must not submit B (${width}px)`)

    // Normal click on menu revision B submits B.
    await Promise.all([
      page.waitForResponse('**/mobile/api/menu'),
      page.locator('.inbox-actions button', { hasText: 'Option A' }).click(),
    ])
    assert.equal(writes.length, 1)
    assert.equal(writes[0].body.revision, REV_B)

    // 3. Home: hold Space on Deny for approval A -> replace with approval B -> release Space => 0 writes, card not opened.
    writes.length = 0
    await page.evaluate(() => { window.opened = [] })
    await render({ surface: 'home', panes: [approvalPane('home-A')] })
    await page.locator('.inbox-actions button', { hasText: 'No' }).focus()
    await page.keyboard.down('Space')
    await render({ surface: 'home', panes: [approvalPane('home-B')] })
    await page.keyboard.up('Space')
    await page.waitForTimeout(50)
    assert.deepEqual(writes, [], `Home held Space on approval A->B must not submit B (${width}px)`)
    assert.deepEqual(await page.evaluate(() => window.opened), [], `Home focus recovery must not click .home-open on Space release (${width}px)`)

    // 4. WaitingPanel: hold Space on Deny for approval A -> replace with approval B -> release Space => 0 writes.
    writes.length = 0
    await render({ surface: 'waiting', panes: [approvalPane('wait-A')] })
    await page.locator('.inbox-actions button', { hasText: 'No' }).focus()
    await page.keyboard.down('Space')
    await render({ surface: 'waiting', panes: [approvalPane('wait-B')] })
    await page.keyboard.up('Space')
    await page.waitForTimeout(50)
    assert.deepEqual(writes, [], `WaitingPanel held Space on approval A->B must not submit B (${width}px)`)

    // 5. Live: hold Space on Deny for approval A -> replace with approval B -> release Space => 0 writes.
    writes.length = 0
    await render({ surface: 'live', panes: [approvalPane('live-A')] })
    await page.locator('.live-approval .live-deny').focus()
    await page.keyboard.down('Space')
    await render({ surface: 'live', panes: [approvalPane('live-B')] })
    await page.keyboard.up('Space')
    await page.waitForTimeout(50)
    assert.deepEqual(writes, [], `Live held Space on approval A->B must not submit B (${width}px)`)

    // Normal click on Live approval B submits B.
    await Promise.all([
      page.waitForResponse('**/mobile/api/approval'),
      page.locator('.live-approval .live-deny').click(),
    ])
    assert.equal(writes.length, 1)
    assert.equal(writes[0].body.approval, 'live-B')
    assert.equal(writes[0].body.choice, 3)

    // 6. AgentBrowser: SignedAskCard Allow and AgentBrowserCard Done across replacement => 0 writes.
    writes.length = 0
    await render({ surface: 'browser', panes: [browserPane()], signedRequests: [signedReq('signed-A', 'Read page A')] })
    await page.locator('.signed-allow').focus()
    await page.keyboard.down('Space')
    await render({ surface: 'browser', panes: [browserPane()], signedRequests: [signedReq('signed-B', 'Read page B')] })
    await page.keyboard.up('Space')
    await page.waitForTimeout(50)
    assert.deepEqual(writes, [], `SignedAskCard held Space on Allow A->B must not allow B (${width}px)`)

    await render({ surface: 'browser', panes: [browserPane()], asks: [{ id: 'ask-A', pane: '%41', text: 'Sign in A', at: 100 }] })
    await page.locator('.agent-browser-actions button', { hasText: 'Done' }).focus()
    await page.keyboard.down('Space')
    await render({ surface: 'browser', panes: [browserPane()], asks: [{ id: 'ask-B', pane: '%41', text: 'Sign in B', at: 101 }] })
    await page.keyboard.up('Space')
    await page.waitForTimeout(50)
    assert.deepEqual(writes, [], `AgentBrowserCard held Space on Done A->B must not dismiss B (${width}px)`)

    // 7. Touch tap across replacement (touchStart -> replace -> touchEnd) must submit 0 writes on every surface.
    const touchSwap = async (label, selector, before, after) => {
      writes.length = 0
      await render(before)
      const rect = await page.locator(selector).first().boundingBox()
      assert.ok(rect, `Expected bounding box for ${label}`)
      const pt = { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 }
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [pt] })
      await page.waitForTimeout(30)
      await render(after)
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
      await page.waitForTimeout(200)
      assert.deepEqual(writes, [], `Touch tap across ${label} replacement must not submit replacement (${width}px)`)
    }
    await touchSwap('Inbox approval', '.inbox-actions button:has-text("No")',
      { surface: 'inbox', panes: [approvalPane('t-in-A')] }, { surface: 'inbox', panes: [approvalPane('t-in-B')] })
    await touchSwap('Home approval', '.inbox-actions button:has-text("No")',
      { surface: 'home', panes: [approvalPane('t-home-A')] }, { surface: 'home', panes: [approvalPane('t-home-B')] })
    await touchSwap('WaitingPanel approval', '.inbox-actions button:has-text("No")',
      { surface: 'waiting', panes: [approvalPane('t-wait-A')] }, { surface: 'waiting', panes: [approvalPane('t-wait-B')] })
    await touchSwap('Inbox menu', '.inbox-actions button:has-text("Option A")',
      { surface: 'inbox', panes: [menuPane(REV_A)] }, { surface: 'inbox', panes: [menuPane(REV_B)] })
    await touchSwap('Live approval', '.live-approval .live-deny',
      { surface: 'live', panes: [approvalPane('t-live-A')] }, { surface: 'live', panes: [approvalPane('t-live-B')] })
    await touchSwap('SignedAskCard Allow', '.signed-allow',
      { surface: 'browser', panes: [browserPane()], signedRequests: [signedReq('t-s-A', 'Read A')] },
      { surface: 'browser', panes: [browserPane()], signedRequests: [signedReq('t-s-B', 'Read B')] })
    await touchSwap('AgentBrowserCard Done', '.agent-browser-actions button:has-text("Done")',
      { surface: 'browser', panes: [browserPane()], asks: [{ id: 't-k-A', pane: '%41', text: 'Sign in A', at: 100 }] },
      { surface: 'browser', panes: [browserPane()], asks: [{ id: 't-k-B', pane: '%41', text: 'Sign in B', at: 101 }] })

    // ChoiceDock (keyed by approval.id like Chat.tsx/QuickReply.tsx): touchStart -> replace -> touchEnd => 0 choices.
    await page.evaluate(() => { window.dockChosen = [] })
    await render({ surface: 'dock', panes: [approvalPane('dock-A')] })
    const dockRect = await page.locator('.choice-options button').last().boundingBox()
    assert.ok(dockRect)
    const dockPt = { x: dockRect.x + dockRect.width / 2, y: dockRect.y + dockRect.height / 2 }
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [dockPt] })
    await page.waitForTimeout(30)
    await render({ surface: 'dock', panes: [approvalPane('dock-B')] })
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
    await page.waitForTimeout(200)
    assert.deepEqual(await page.evaluate(() => window.dockChosen), [], `ChoiceDock touch tap across A->B must not submit B (${width}px)`)

    // Plain touch tap on ChoiceDock without replacement still submits.
    await page.evaluate(() => { window.dockChosen = [] })
    await render({ surface: 'dock', panes: [approvalPane('dock-ok')] })
    const dockOkRect = await page.locator('.choice-options button').last().boundingBox()
    assert.ok(dockOkRect)
    const dockOkPt = { x: dockOkRect.x + dockOkRect.width / 2, y: dockOkRect.y + dockOkRect.height / 2 }
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [dockOkPt] })
    await page.waitForTimeout(20)
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
    await page.waitForFunction(() => window.dockChosen.length === 1)
    assert.deepEqual(await page.evaluate(() => window.dockChosen), [{ kind: 'approval', id: 'dock-ok', choice: 3 }])

    // TaskAnswer / TaskNeeds: touchStart -> replace (same helper approval change AND helper shift) -> touchEnd => 0 writes.
    await touchSwap('TaskAnswer approval replacement', '.task-answer-actions button:has-text("No, deny")',
      { surface: 'task', panes: [{ ...approvalPane('task-A'), thread: 't-1' }] },
      { surface: 'task', panes: [{ ...approvalPane('task-B'), thread: 't-2' }] })
    const helperX = { ...approvalPane('helper-X'), id: '%51', pane_name: 'Helper X', since: 200 }
    const helperY = { ...approvalPane('helper-Y'), id: '%52', pane_name: 'Helper Y', since: 100 }
    await touchSwap('TaskAnswer two-helper shift', '.task-answer-actions button:has-text("No, deny")',
      { surface: 'task', panes: [helperX, helperY] },
      { surface: 'task', panes: [helperY] })

    // Plain touch tap on TaskAnswer without replacement still submits.
    writes.length = 0
    await render({ surface: 'task', panes: [approvalPane('task-ok')] })
    const taskRect = await page.locator('.task-answer-actions button', { hasText: 'No, deny' }).boundingBox()
    assert.ok(taskRect)
    const taskPt = { x: taskRect.x + taskRect.width / 2, y: taskRect.y + taskRect.height / 2 }
    await Promise.all([
      page.waitForResponse('**/mobile/api/approval'),
      (async () => {
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [taskPt] })
        await page.waitForTimeout(20)
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
      })(),
    ])
    assert.equal(writes.length, 1, `Plain touch tap on TaskAnswer must still submit (${width}px)`)
    assert.equal(writes[0].body.approval, 'task-ok')

    // Two-row shift: touch X's No, X leaves and Y moves up under the finger, touchEnd -> 0 writes.
    const rowX = { ...approvalPane('shift-X'), id: '%41', since: 200 }
    const rowY = { ...approvalPane('shift-Y'), id: '%42', since: 100 }
    await touchSwap('Inbox two-row shift', '.inbox-row[data-pane="%41"] .inbox-actions button:has-text("No")',
      { surface: 'inbox', panes: [rowX, rowY] }, { surface: 'inbox', panes: [rowY] })

    // Plain touch tap without replacement still submits.
    writes.length = 0
    await render({ surface: 'inbox', panes: [approvalPane('tap-ok-A')] })
    const tapRect = await page.locator('.inbox-actions button', { hasText: 'No' }).boundingBox()
    assert.ok(tapRect)
    const tapPt = { x: tapRect.x + tapRect.width / 2, y: tapRect.y + tapRect.height / 2 }
    await Promise.all([
      page.waitForResponse('**/mobile/api/approval'),
      (async () => {
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [tapPt] })
        await page.waitForTimeout(20)
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
      })(),
    ])
    assert.equal(writes.length, 1, `Plain touch tap must still submit (${width}px)`)
    assert.equal(writes[0].body.approval, 'tap-ok-A')

    // Screen-reader style element.click() with no pointerdown/keydown still submits on Inbox and Live.
    writes.length = 0
    await render({ surface: 'inbox', panes: [approvalPane('sr-inbox')] })
    await Promise.all([
      page.waitForResponse('**/mobile/api/approval'),
      page.evaluate(() => [...document.querySelectorAll('.inbox-actions button')].find(b => b.textContent.startsWith('No')).click()),
    ])
    assert.equal(writes.length, 1)
    assert.equal(writes[0].body.approval, 'sr-inbox')

    writes.length = 0
    await render({ surface: 'live', panes: [approvalPane('sr-live')] })
    await Promise.all([
      page.waitForResponse('**/mobile/api/approval'),
      page.evaluate(() => document.querySelector('.live-approval .live-deny').click()),
    ])
    assert.equal(writes.length, 1)
    assert.equal(writes[0].body.approval, 'sr-live')

    // Live drag-off regression (r2 blocking 1): mouse press Approve dragged off, then element.click() Deny
    // must never submit choice 1 (Approve); and mirror case Deny dragged off, then element.click() Approve.
    const mouseDragOff = async selector => {
      const rect = await page.locator(selector).first().boundingBox()
      assert.ok(rect)
      await page.mouse.move(rect.x + rect.width / 2, rect.y + rect.height / 2)
      await page.mouse.down()
      await page.mouse.move(2, 2, { steps: 4 })
      await page.mouse.up()
      await page.waitForTimeout(50)
    }
    writes.length = 0
    await render({ surface: 'live', panes: [approvalPane('drag-live-1')] })
    await mouseDragOff('.live-approval .live-approve')
    await page.evaluate(() => document.querySelector('.live-approval .live-deny').click())
    await page.waitForTimeout(200)
    assert.deepEqual(writes, [], `Live Approve drag-off followed by Deny click must never send choice 1 (${width}px)`)

    writes.length = 0
    await render({ surface: 'live', panes: [approvalPane('drag-live-2')] })
    await mouseDragOff('.live-approval .live-deny')
    await page.evaluate(() => document.querySelector('.live-approval .live-approve').click())
    await page.waitForTimeout(200)
    assert.deepEqual(writes, [], `Live Deny drag-off followed by Approve click must never send choice 3 (${width}px)`)

    // 8. Blocking 2: Inbox and WaitingPanel keep keyboard focus on the row open button across A->B replacement.
    await render({ surface: 'inbox', panes: [approvalPane('focus-in-A')] })
    await page.locator('.inbox-row[data-pane="%41"] .inbox-open').focus()
    await render({ surface: 'inbox', panes: [approvalPane('focus-in-B')] })
    const inboxFocused = await page.evaluate(() => ({
      isOpenBtn: document.activeElement?.classList.contains('inbox-open') ?? false,
      pane: document.activeElement?.closest('.inbox-row')?.getAttribute('data-pane') ?? null,
    }))
    assert.deepEqual(inboxFocused, { isOpenBtn: true, pane: '%41' }, `Inbox must keep focus on .inbox-open across A->B (${width}px)`)

    await render({ surface: 'waiting', panes: [approvalPane('focus-w-A')] })
    await page.locator('.l-waiting [data-pane="%41"] .home-open').focus()
    await render({ surface: 'waiting', panes: [approvalPane('focus-w-B')] })
    const waitingFocused = await page.evaluate(() => ({
      isOpenBtn: document.activeElement?.classList.contains('home-open') ?? false,
      pane: document.activeElement?.closest('[data-pane]')?.getAttribute('data-pane') ?? null,
    }))
    assert.deepEqual(waitingFocused, { isOpenBtn: true, pane: '%41' }, `WaitingPanel must keep focus on .home-open across A->B (${width}px)`)

    // 9. Legacy UI (server/app.js) menu buttons: touch tap across revA->revB must not submit revB.
    const legacyPage = await context.newPage()
    legacyPage.setDefaultTimeout(5000)
    const legacyWrites = []
    try {
      const legacyPane = {
        id: '%21', tmux_session: '$1', label: 'Legacy', dir: '/fixture', agent: 'claude',
        state: 'Input needed', writable: true, thread: 'legacy-thread', holdEpoch: 'fixture-epoch', approval: null,
      }
      const legacyAttention = rev => ({
        id: 'legacy-menu', reason: 'menu', text: 'Pick format?\n❯ 1. PNG\n  2. WebP',
        question: 'Pick format?', menu_verified: rev,
        options: [{ id: 1, text: 'PNG', selected: true }, { id: 2, text: 'WebP' }],
      })
      await legacyPage.routeWebSocket('**/*', socket => socket.close())
      await legacyPage.route('**/*', route => {
        const req = route.request(), url = new URL(req.url())
        if (url.origin !== origin) return route.abort('blockedbyclient')
        if (url.pathname.startsWith('/mobile/api/')) {
          if (req.method() !== 'GET') {
            legacyWrites.push({ path: url.pathname, body: req.postDataJSON() })
            return route.fulfill({ json: { accepted: true } })
          }
          const shown = { ...legacyPane, attention: legacyAttention(REV_A) }
          if (url.pathname === '/mobile/api/sessions') return route.fulfill({ json: { sessions: [shown], default_thread: legacyPane.thread } })
          if (url.pathname === '/mobile/api/chat') return route.fulfill({ json: { ...shown, session: legacyPane.id, messages: [], busy: false, earlier: 0 } })
          return route.fulfill({ json: {} })
        }
        if (url.pathname === '/mobile/chat/') return route.fulfill({ contentType: 'text/html', body: readFileSync(path.join(serverDir, 'index.html')) })
        if (url.pathname === '/mobile/app.js') return route.fulfill({ contentType: 'text/javascript', body: readFileSync(path.join(serverDir, 'app.js')) })
        if (url.pathname.startsWith('/mobile/vendor/')) {
          return route.fulfill({ contentType: 'text/javascript', body: readFileSync(path.join(serverDir, 'vendor', path.basename(url.pathname))) })
        }
        return route.fulfill({ status: 204, body: '' })
      })
      const legacyCdp = await context.newCDPSession(legacyPage)
      await legacyPage.goto(`${origin}/mobile/chat/?session=%2521`)
      await legacyPage.locator('#attention-card .opts button').first().waitFor()
      legacyWrites.length = 0
      const legRect = await legacyPage.locator('#attention-card .opts button').first().boundingBox()
      assert.ok(legRect)
      const legPt = { x: legRect.x + legRect.width / 2, y: legRect.y + legRect.height / 2 }
      await legacyCdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [legPt] })
      await legacyPage.waitForTimeout(30)
      await legacyPage.evaluate(value => updateAttention(value), legacyAttention(REV_B))
      await legacyCdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
      await legacyPage.waitForTimeout(250)
      assert.deepEqual(legacyWrites, [], `Legacy menu touch tap across revA->revB must not submit revB (${width}px)`)

      const legOkRect = await legacyPage.locator('#attention-card .opts button').first().boundingBox()
      assert.ok(legOkRect)
      const legOkPt = { x: legOkRect.x + legOkRect.width / 2, y: legOkRect.y + legOkRect.height / 2 }
      await Promise.all([
        legacyPage.waitForResponse('**/mobile/api/menu'),
        (async () => {
          await legacyCdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [legOkPt] })
          await legacyPage.waitForTimeout(20)
          await legacyCdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
        })(),
      ])
      assert.equal(legacyWrites.length, 1, `Legacy menu plain tap must still submit (${width}px)`)
      assert.equal(legacyWrites[0].body.revision, REV_B)
    } finally { await legacyPage.close() }

    console.log(`Answer identity (Inbox, Home, WaitingPanel, Live, AgentBrowser, ChoiceDock, TaskAnswer, legacy menu + touch + focus) passed at ${width}px`)
  } finally {
    await context.close()
  }
}

async function main() {
  const { outputFiles: [code] } = await esbuild.build({
    stdin: { contents: entry, sourcefile: 'answer-identity-harness.tsx', loader: 'tsx', resolveDir: path.join(__dirname, 'src') },
    bundle: true, write: false, format: 'iife', jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"production"' },
    loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty' },
    plugins: [{
      name: 'mock-live-transport',
      setup(build) {
        build.onResolve({ filter: /^(?:@pipecat-ai\/(?:client-js|small-webrtc-transport)|\.\/deviceVoice)$/ },
          args => ({ path: args.path, namespace: 'live-fixture' }))
        build.onResolve({ filter: /^\.\.?\// }, ({ resolveDir, path: name }) => {
          const source = ['.ts', '.tsx'].map(ext => path.resolve(resolveDir, name + ext)).find(existsSync)
          if (source) return { path: source }
        })
        build.onLoad({ filter: /.*/, namespace: 'live-fixture' }, args => ({ contents: mocks[args.path] }))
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
