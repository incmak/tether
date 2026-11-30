// B505: a desktop layout switch keeps the selected chat and live terminal mounted.
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, prefsStore } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const origin = 'http://127.0.0.1:5378'
const workspaceQuery = '(min-width: 900px) and (hover: hover) and (pointer: fine)'
const session = '$fixture'
const panes = ['Alpha', 'Beta'].map((name, index) => ({
  id: `%${index + 1}`, tmux_session: session, label: 'Breakpoint fixture', pane_name: name,
  agent: 'claude', dir: '/fixture', state: 'Idle', writable: true, thread: `thread-${index}`, approval: null, finished: 100 + index,
}))
const [alpha, beta] = panes
const alreadySeen = { [alpha.id]: 110, [beta.id]: 110 }
const selectedChat = `.chat-panel[data-pane="${alpha.id}"]`
const livePath = '/terminal/live/'
const terminalTitle = 'Fixture terminal'
const messages = Array.from({ length: 40 }, (_, index) => ({
  id: `message-${index}`, role: index % 2 ? 'assistant' : 'user',
  text: `Message ${index + 1}. ${'The selected chat stays in place when the workspace changes size. '.repeat(7)}`,
}))

async function layoutAt(page, width) {
  const wide = width >= 900
  await page.waitForFunction(({ query, wide }) => matchMedia(query).matches === wide, { query: workspaceQuery, wide })
  const bar = page.locator('.workspace-bar')
  if (wide) await bar.waitFor({ state: 'visible' })
  else await bar.waitFor({ state: 'detached' })
}

async function cross(page, width) {
  await page.setViewportSize({ width, height: 800 })
  await layoutAt(page, width)
}

async function fixture(browser, run, { deskPanes = [alpha], startWidth = 1280, glass = false, transcript = [], seen = alreadySeen } = {}) {
  const context = await browser.newContext({ viewport: { width: startWidth, height: 800 }, hasTouch: false, serviceWorkers: 'block' })
  try {
    const page = await context.newPage()
    page.setDefaultTimeout(8000)
    const desk = { count: deskPanes.length, panes: deskPanes.map(pane => pane.id), focus: deskPanes.indexOf(alpha) }
    const prefs = {
      selected: alpha.id, voiceOff: true, voiceSound: false, uiUsage: false, attention: false, agentBubble: false, seen,
      layout: { desktop: { sidebar: false, inbox: false }, active: session, desks: { [session]: desk } },
      ...(glass ? { look: { layout: 'classic', surface: 'glass', backdrop: 'ember' } } : {}),
    }
    const store = prefsStore()
    const frameLoads = [], prefsWrites = [], errors = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('request', request => {
      const url = new URL(request.url())
      // Frame documents have arg. LiveTerminal also fetches the same path without arg to check the status.
      if (url.pathname === livePath && url.searchParams.has('arg') && request.isNavigationRequest()) {
        frameLoads.push(url.searchParams.get('arg'))
      }
      // Record the keys each prefs write changes. A body without changes counts as an unknown write.
      if (url.pathname === '/mobile/api/prefs' && !['GET', 'HEAD', 'OPTIONS'].includes(request.method())) {
        let changes
        try { changes = request.postDataJSON()?.changes } catch { changes = undefined }
        prefsWrites.push(...(changes && typeof changes === 'object' ? Object.keys(changes) : ['(unknown body)']))
      }
    })
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname === livePath) return route.fulfill({ contentType: 'text/html', body: `<!doctype html><title>${terminalTitle}</title>` })
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? store.get() : store.post(request.postDataJSON()) })
        if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        const pane = panes.find(pane => pane.id === url.searchParams.get('session')) ?? alpha
        const responses = {
          sessions: { sessions: panes, default_thread: alpha.thread },
          chat: { version: 'fixture', messages: transcript, busy: false, session: pane.id, thread: pane.thread,
            agent: pane.agent, state: pane.state, writable: pane.writable, earlier: 0, limit: 40, approval: null },
          footer: { observed: true }, host: { name: 'Fixture' }, 'projects/marks': {}, 'projects/backlog': { text: '' },
          'side-shells': { shells: [] }, 'work/board': { revision: 1, projects: [], items: [], stages: [] },
          catalog: { commands: [], plugins: [], mcp: [] }, usage: { claude: null, codex: null },
          subagents: { main: {}, agents: [], tasks: [] }, 'codex-runs': { runs: [] },
          'browser/agents': { enabled: false, available: false, agents: [], asks: [] },
          'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
        }
        return route.fulfill({ json: responses[endpoint] ?? {} })
      }
      if (!url.pathname.startsWith('/chat/') || request.method() !== 'GET' || url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404 })
      const file = url.pathname === '/chat/' ? path.join(dist, 'index.html') : path.resolve(dist, '.' + url.pathname.slice('/chat'.length))
      assert.ok(file.startsWith(dist + path.sep))
      if (glass && file.endsWith('.css')) {
        // Headless Chromium has no installed app window. Activate only its overlay media query in the built CSS.
        const css = await fs.readFile(file, 'utf8')
        return route.fulfill({ contentType: 'text/css', body: css.replaceAll(/\(display-mode:\s*window-controls-overlay\)/g, '(min-width: 0px)') })
      }
      return route.fulfill({ path: file })
    })
    await page.addInitScript(({ prefs, glass }) => {
      if (window !== window.top) return
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(prefs))
      if (glass) {
        const overlay = Object.assign(new EventTarget(), {
          visible: true, getTitlebarAreaRect: () => new DOMRect(0, 0, innerWidth - 138, 32),
        })
        Object.defineProperty(navigator, 'windowControlsOverlay', { value: overlay })
      }
    }, { prefs, glass })
    await page.goto(`${origin}/chat/?session=${encodeURIComponent(alpha.id)}`)
    await layoutAt(page, startWidth)
    const chat = page.locator(selectedChat)
    await chat.waitFor()
    await run({ page, chat, frameLoads, prefsWrites, desk })
    assert.deepEqual(errors, [], 'No uncaught browser exceptions')
  } finally {
    await context.close()
  }
}

async function terminalReady(page) {
  await page.locator(`${selectedChat} iframe[title="Live terminal"]`).waitFor()
  await page.waitForFunction(({ selector, title }) => {
    const frame = document.querySelector(`${selector} iframe[title="Live terminal"]`)
    return frame?.contentDocument?.title === title
  }, { selector: selectedChat, title: terminalTitle })
}

async function markTerminal(page, chat) {
  await chat.getByRole('button', { name: 'Open terminal', exact: true }).click()
  await terminalReady(page)
  return chat.evaluate(panel => {
    panel.__b505 = 1
    const frame = panel.querySelector('iframe[title="Live terminal"]')
    frame.contentWindow.__b505 = 1
    return new URL(frame.src).searchParams.get('arg')
  })
}

async function terminalCross(page, chat, width) {
  await cross(page, width)
  await terminalReady(page)
  return chat.evaluate(panel => ({
    width: innerWidth,
    chat: panel.__b505 === 1,
    frame: panel.querySelector('iframe[title="Live terminal"]').contentWindow.__b505 === 1,
  }))
}

function assertTerminal(frameLoads, arg, markers) {
  const loads = frameLoads.filter(value => value === arg).length
  assert.equal(loads, 1, `Selected terminal frame loaded ${loads} times. Chat and frame markers: ${JSON.stringify(markers)}`)
  for (const { width, chat, frame } of markers) assert.ok(chat && frame, `Both markers survive at ${width}px`)
}

function bareLayout(chat) {
  return chat.evaluate(panel => {
    const shell = panel.closest('.app-shell')
    const wrappers = []
    for (let node = panel.parentElement; node !== shell; node = node.parentElement) {
      // React leaves an empty style attribute when the grid tracks go. It sets nothing, so only a filled one counts.
      const attrs = node.getAttributeNames().filter(name => name !== 'style' || node.style.length)
      wrappers.push({ names: [...node.classList], display: getComputedStyle(node).display, attrs })
    }
    const width = element => element.getBoundingClientRect().width
    return { wraps: wrappers, fillsShell: Math.abs(width(panel) - width(shell)) <= 1 }
  })
}

function assertBare({ wraps, fillsShell }) {
  assert.deepEqual(wraps, ['pane-host-slot', 'pane-host-slots', 'pane-host-body', 'pane-host'].map(name => ({
    names: [name], display: 'contents', attrs: ['class'],
  })), 'The bare wrappers have only a class and generate no boxes')
  assert.ok(fillsShell, 'At 800px without a rail or sidebar the chat fills the shell width')
}

async function measureWhenReady(page, measure, expected) {
  try {
    const result = await page.waitForFunction(measure, { selector: selectedChat, expected })
    return await result.jsonValue()
  } catch (error) {
    if (error.name !== 'TimeoutError') throw error
    // Report the rendered state in the assertion if it never reached the expected state.
    return page.evaluate(measure, { selector: selectedChat })
  }
}

function readingState({ selector, expected }) {
  const view = document.querySelector(`${selector} .chat-page .chat-scroll`)
  if (!view) return null
  const top = view.getBoundingClientRect().top
  const row = Array.from(view.querySelectorAll('[data-msg-id]')).find(element => {
    const rect = element.getBoundingClientRect()
    return rect.height > 0 && rect.bottom > top
  })
  const state = { width: innerWidth, viewWidth: view.clientWidth, id: row?.dataset.msgId ?? null,
    offset: row ? row.getBoundingClientRect().top - top : null,
    bottomGap: view.scrollHeight - view.clientHeight - view.scrollTop }
  const ready = !expected || (state.width === expected.width && state.id === expected.id
    && Math.abs(state.offset - expected.offset) <= 2 && (expected.previousWidth === undefined
      ? state.bottomGap >= 90 && !!view.parentElement.querySelector('.jump-button')
      : state.viewWidth !== expected.previousWidth))
  return ready ? state : null
}

async function assertReadingPosition(page, chat, id, widths) {
  const row = chat.locator(`.chat-page [data-msg-id="${id}"]`)
  const offset = -12
  const width = await row.evaluate((element, offset) => {
    const view = element.closest('.chat-scroll')
    view.scrollTop += element.getBoundingClientRect().top - view.getBoundingClientRect().top - offset
    return innerWidth
  }, offset)
  const saved = await measureWhenReady(page, readingState, { width, id, offset })
  assert.ok(saved?.bottomGap >= 90, `Reading fixture starts above the bottom: ${JSON.stringify(saved)}`)
  assert.ok(saved.id === id && saved.offset !== 0 && Math.abs(saved.offset - offset) <= 2,
    `Reading fixture starts at ${id} with a non-zero offset: ${JSON.stringify(saved)}`)
  let previousWidth = saved.viewWidth
  for (const width of widths) {
    await cross(page, width)
    const state = await measureWhenReady(page, readingState, { width, id, offset: saved.offset, previousWidth })
    assert.ok(state?.width === width && state.viewWidth !== previousWidth && state.id === id && Math.abs(state.offset - saved.offset) <= 2,
      `At ${width}px expected ${id} at offset ${saved.offset}px: ${JSON.stringify(state)}`)
    previousWidth = state.viewWidth
  }
  console.log(`  ${[width, ...widths].join(' → ')}: ${id} stayed first, within 2px of offset ${saved.offset}px`)
}

function caretState({ selector, expected }) {
  const input = document.querySelector(`${selector} .composer textarea`)
  if (!input) return null
  const style = getComputedStyle(input)
  const state = { width: innerWidth, inputWidth: input.offsetWidth, height: input.offsetHeight,
    clientHeight: input.clientHeight, scrollHeight: input.scrollHeight, scrollTop: input.scrollTop,
    lineHeight: parseFloat(style.lineHeight), focused: document.activeElement === input,
    selection: [input.selectionStart, input.selectionEnd] }
  const ready = !expected || (state.width === expected.width && state.inputWidth !== expected.previousWidth
    && state.height === 180 && (expected.end
      ? state.scrollTop + state.clientHeight >= state.scrollHeight - 2
      : state.scrollTop <= state.lineHeight))
  return ready ? state : null
}

async function assertCaretPosition(page, input) {
  const draft = 'A long draft for the caret check. '.repeat(100)
  await input.fill(draft)
  await input.evaluate(element => element.setSelectionRange(element.value.length, element.value.length))
  const wide = await page.evaluate(caretState, { selector: selectedChat })
  assert.ok(wide?.width === 1280 && wide.focused && wide.selection.every(at => at === draft.length),
    `Start at 1280px with focus and the caret at the end: ${JSON.stringify(wide)}`)
  await cross(page, 560)
  const end = await measureWhenReady(page, caretState, { width: 560, previousWidth: wide.inputWidth, end: true })
  assert.ok(end?.width === 560 && end.inputWidth !== wide.inputWidth && end.height === 180 && end.focused
    && end.selection.every(at => at === draft.length) && end.scrollTop + end.clientHeight >= end.scrollHeight - 2,
    `At 560px the capped draft shows the caret at the end: ${JSON.stringify(end)}`)

  await input.evaluate(element => { element.setSelectionRange(0, 0); element.scrollTop = element.scrollHeight })
  const beforeStart = await page.evaluate(caretState, { selector: selectedChat })
  assert.ok(beforeStart?.focused && beforeStart.selection.every(at => at === 0) && beforeStart.scrollTop > beforeStart.lineHeight,
    `Before widening, the caret is at the start and out of view: ${JSON.stringify(beforeStart)}`)
  await cross(page, 800)
  const start = await measureWhenReady(page, caretState, { width: 800, previousWidth: beforeStart.inputWidth, end: false })
  assert.ok(start?.width === 800 && start.inputWidth !== beforeStart.inputWidth && start.height === 180 && start.focused
    && start.selection.every(at => at === 0) && start.scrollTop <= start.lineHeight,
    `At 800px the capped draft shows the caret at the start: ${JSON.stringify(start)}`)
  await cross(page, 1280)
  console.log('  1280 → 560 → 800: the capped draft scrolled down to the end and up to the start')
}

async function singlePane(browser) {
  await fixture(browser, async ({ page, chat, frameLoads }) => {
    // Opening a pane with an unseen finished turn still marks that turn as seen.
    await page.waitForFunction(({ id, finished }) => {
      const prefs = JSON.parse(localStorage.getItem('tmux-chat.prefs.v1'))
      return prefs.seen[id] >= finished
    }, alpha)
    const arg = await markTerminal(page, chat)
    const narrow = await terminalCross(page, chat, 800)
    const bare = await bareLayout(chat)
    const mid = await terminalCross(page, chat, 1100)
    const wide = await terminalCross(page, chat, 1280)
    assertTerminal(frameLoads, arg, [narrow, mid, wide])
    assertBare(bare)
    console.log('  1280 → 800 → 1100 → 1280: 1 frame load, both markers survived, bare chat filled the shell')
  }, { seen: { [beta.id]: alreadySeen[beta.id] } })
}

async function chatState(browser) {
  await fixture(browser, async ({ page, chat }) => {
    const messageList = chat.locator('.chat-page .chat-scroll > .messages')
    await messageList.getByText(/^Message 40\./).waitFor({ state: 'attached' })
    const input = chat.locator('.composer textarea')
    const draft = 'Keep this draft through the resize.'
    const caret = 12
    await input.fill(draft)
    await input.evaluate((element, caret) => element.setSelectionRange(caret, caret), caret)
    await messageList.evaluate(list => {
      const scroller = list.parentElement
      if (scroller.scrollHeight <= scroller.clientHeight) throw new Error('The fixture conversation must scroll')
      list.__b505 = 1
      scroller.scrollTop = scroller.scrollHeight
    })
    const stateAt = async width => {
      await cross(page, width)
      // .messages holds the content. Its parent .chat-scroll is the actual scroll container.
      await page.waitForFunction(selector => {
        const scroll = document.querySelector(`${selector} .chat-page .chat-scroll`)
        return scroll && scroll.scrollHeight > scroll.clientHeight && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight <= 2
      }, selectedChat)
      return messageList.evaluate(list => {
        const input = list.closest('.chat-panel').querySelector('.composer textarea')
        return { width: innerWidth, sameMessages: list.__b505 === 1, focused: document.activeElement === input,
          value: input.value, selection: [input.selectionStart, input.selectionEnd] }
      })
    }
    const states = [await stateAt(800), await stateAt(1280)]
    assert.deepEqual(states, [800, 1280].map(width => ({ width, sameMessages: true, focused: true, value: draft, selection: [caret, caret] })))
    console.log('  1280 → 800 → 1280: same message list, at bottom, draft and focus kept, caret at 12')

    await assertReadingPosition(page, chat, 'message-19', [800, 560, 1100, 1280])

    await input.fill('A long draft needs more lines when the composer gets narrower. '.repeat(4).trim())
    const wideHeight = await input.evaluate(element => element.clientHeight)
    const inputHeight = async (width, narrow) => {
      await cross(page, width)
      await page.waitForFunction(({ selector, wideHeight, narrow }) => {
        const box = document.querySelector(`${selector} .composer textarea`)
        return box && box.scrollHeight - box.clientHeight <= 2
          && (narrow ? box.clientHeight > wideHeight : box.clientHeight === wideHeight)
      }, { selector: selectedChat, wideHeight, narrow })
    }
    await inputHeight(560, true)
    await inputHeight(1280, false)
    console.log('  A long draft rewrapped as the composer narrowed and widened')

    await assertCaretPosition(page, input)

    const menu = chat.locator('.keys-menu')
    await chat.locator('.keys-container > button').click()
    await chat.locator('.keys-menu:popover-open').waitFor()
    await cross(page, 800)
    await menu.waitFor()
    assert.equal(await menu.getAttribute('popover'), null, 'The narrow menu uses its inline layout')
    assert.equal(await menu.getAttribute('style'), null, 'The wide popover geometry is cleared')
    await cross(page, 1280)
    await chat.locator('.keys-menu:popover-open').waitFor()
    console.log('  An open header menu also adopted each layout')
  }, { transcript: messages })
}

async function splitDesk(browser) {
  await fixture(browser, async ({ page, chat, frameLoads, prefsWrites, desk }) => {
    const selectedSlot = '.workspace .slot.focused[data-slot="1"]'
    await page.locator(`${selectedSlot} ${selectedChat}`).waitFor()
    assert.deepEqual(await page.locator('.slot .chat-panel').evaluateAll(panels => panels.map(panel => panel.dataset.pane)), [beta.id, alpha.id])
    const saved = () => page.evaluate(session => {
      const prefs = JSON.parse(localStorage.getItem('tmux-chat.prefs.v1'))
      return { desk: prefs.layout.desks[session], pending: Object.keys(JSON.parse(localStorage.getItem('tmux-chat.prefs.pending') ?? '{}')) }
    }, session)
    const arg = await markTerminal(page, chat)
    const writesBefore = prefsWrites.length
    const narrow = await terminalCross(page, chat, 800)
    const shown = await page.locator('.chat-panel').evaluateAll(panels => panels.map(panel => panel.dataset.pane))
    const bare = await bareLayout(chat)
    const wide = await terminalCross(page, chat, 1280)
    assertTerminal(frameLoads, arg, [narrow, wide])
    assert.deepEqual(shown, [alpha.id], 'Only the selected pane appears in bare mode')
    assertBare(bare)
    assert.equal(await page.locator('.workspace .slot').count(), 2)
    assert.equal(await page.locator(`${selectedSlot} ${selectedChat}`).count(), 1, 'Alpha returns to its focused slot at index 1')
    // Showing a pane may stamp it as seen (App.tsx). A crossing must not write or queue any other key, the desk most of all.
    const after = await saved()
    assert.deepEqual([...prefsWrites.slice(writesBefore), ...after.pending].filter(key => key !== 'seen'), [],
      'The crossings send and queue no prefs key except seen')
    assert.deepEqual(after.desk, desk, 'The saved desk stays the same')
    console.log('  1280 → 800 → 1280: 1 frame load for Alpha, both markers survived, slot 1 restored, desk not written')

    await chat.getByRole('button', { name: 'Back to chat', exact: true }).click()
    await cross(page, 900)
    await assertReadingPosition(page, page.locator(`${selectedSlot} ${selectedChat}`), 'message-25', [899, 900, 800, 1280])
  }, { deskPanes: [beta, alpha], transcript: messages })
}

async function windowControls(browser) {
  await fixture(browser, async ({ page }) => {
    const assertNarrowOverlay = async () => {
      const panel = page.locator(`${selectedChat}[data-wco*="r"]`)
      await panel.waitFor()
      const { patch, padding } = await panel.evaluate(panel => ({
        patch: getComputedStyle(panel, '::after').width,
        padding: parseFloat(getComputedStyle(panel.querySelector('.chat-header')).paddingRight),
      }))
      assert.equal(patch, '138px', 'Glass patch width under the right controls')
      assert.ok(padding >= 154, `Header right padding is ${padding}px, expected at least 154px`)
      assert.equal(await page.locator(':is(.pane-host, .pane-host-body, .pane-host-slots, .pane-host-slot)[data-wco]').count(), 0)
    }
    await page.locator('.app-shell[data-surface="glass"]').waitFor()
    await assertNarrowOverlay()
    await cross(page, 1280)
    await page.locator('.workspace[data-wco*="r"]').waitFor()
    assert.equal(await page.locator(`${selectedChat}[data-wco]`).count(), 0, 'The chat loses its narrow overlay insets')
    assert.equal(await page.locator(':is(.pane-host, .pane-host-body, .pane-host-slots, .pane-host-slot)[data-wco]').count(), 0)
    await cross(page, 800)
    await assertNarrowOverlay()
    // Change the nested panel's size without a window resize or shell mutation.
    await page.locator(selectedChat).evaluate(panel => { panel.style.marginRight = '24px' })
    await page.waitForFunction(selector => {
      const panel = document.querySelector(selector)
      return panel?.style.getPropertyValue('--wco-r') === '114px'
    }, selectedChat)
    console.log('  800 → 1280 → 800: insets followed the panel boxes, 138px patch and at least 154px header padding at 800px')
    console.log('  Resizing only the nested panel updated its right inset to 114px')
  }, { startWidth: 800, glass: true })
}

async function main() {
  const browser = await getBrowser({ local: true })
  const cases = [
    ['Single pane terminal', singlePane],
    ['Chat draft, focus, caret and scroll', chatState],
    ['Selected terminal in slot index 1 of a split desk', splitDesk],
    ['Window Controls Overlay through the bare wrappers', windowControls],
  ]
  let passed = 0
  try {
    for (const [name, run] of cases) {
      try {
        await run(browser)
        passed++
        console.log(`PASS ${name}`)
      } catch (error) {
        console.error(`FAIL ${name}`, error)
      }
    }
  } finally {
    await browser.close()
  }
  console.log(`${passed}/${cases.length} cases passed`)
  if (passed !== cases.length) process.exitCode = 1
}

main().catch(error => { console.error(error); process.exitCode = 1 })
