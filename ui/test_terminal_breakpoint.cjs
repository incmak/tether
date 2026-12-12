// B505: a desktop layout switch keeps the selected chat and live terminal mounted.
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, prefsStore, prefsSettled, emptyApiFixtures } = require('./browser_test_helper.cjs')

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
const betaChat = `.chat-panel[data-pane="${beta.id}"]`
const livePath = '/terminal/live/'
const tallImagePath = '/fixture/b505-tall.svg'
const terminalTitle = 'Fixture terminal'
const messages = Array.from({ length: 40 }, (_, index) => ({
  id: `message-${index}`, role: index % 2 ? 'assistant' : 'user',
  text: `Message ${index + 1}. ${'The selected chat stays in place when the workspace changes size. '.repeat(7)}`,
}))
const longReplies = messages.map(message => {
  if (message.id === 'message-25') return { ...message, text: Array.from({ length: 60 }, (_, index) =>
    `Paragraph ${index + 1}. ${'The selected chat keeps this paragraph in view when the workspace changes width. '.repeat(6).trim()}`,
  ).join('\n\n') }
  if (message.id === 'message-27') return { ...message, text: Array.from({ length: 200 }, (_, index) =>
    `Line ${index + 1} of one long paragraph keeps the reader in place **mark-${index + 1}**.`,
  ).join(' ') }
  return message
})
const tallImageReply = messages.map(message => message.id === 'message-25' ? {
  ...message,
  text: `![Tall fixture image](${tallImagePath})\n\nThis caption follows the image. It starts below the visible chat. The image keeps its place when the chat changes width.`,
} : message)

async function layoutAt(page, width, touch = false) {
  const wide = !touch && width >= 900
  const tablet = touch && width >= 744
  await page.waitForFunction(({ query, wide }) => matchMedia(query).matches === wide, { query: workspaceQuery, wide })
  const workspace = page.locator('.app-shell .workspace')
  if (wide || tablet) await workspace.waitFor({ state: 'visible' })
  else await workspace.waitFor({ state: 'detached' })
  if (touch) await page.locator(tablet ? '.tablet-shell' : '.phone-tabs').waitFor()
}

async function cross(page, width, touch = false) {
  await page.setViewportSize({ width, height: page.viewportSize().height })
  await layoutAt(page, width, touch)
}

async function fixture(browser, run, { deskPanes = [alpha], panels, startWidth = 1280, glass = false, transcript = [], seen = alreadySeen, recentStrip = false, touch = false } = {}) {
  const context = await browser.newContext({ viewport: { width: startWidth, height: touch ? 820 : 800 }, hasTouch: touch, serviceWorkers: 'block' })
  try {
    const page = await context.newPage()
    page.setDefaultTimeout(8000)
    const desk = { count: deskPanes.length, panes: deskPanes.map(pane => pane.id), focus: deskPanes.indexOf(alpha), ...(panels && { panels }) }
    const prefs = {
      selected: alpha.id, voiceOff: true, voiceSound: false, uiUsage: false, attention: false, agentBubble: false, seen,
      layout: { desktop: { sidebar: false, inbox: false }, active: session, desks: { [session]: desk } },
      ...(glass ? { look: { layout: 'classic', surface: 'glass', backdrop: 'ember' } } : {}),
      ...(recentStrip ? { recentStrip, recentTabs: [alpha.id, beta.id] } : {}),
    }
    const store = prefsStore()
    const frameLoads = [], prefsWrites = [], errors = []
    let holdingChat = false, checkChatHold
    const heldChat = new Map()
    async function holdChat() {
      holdingChat = true
      let deadline
      try {
        await new Promise((resolve, reject) => {
          deadline = setTimeout(() => reject(new Error(`No live Chat poll for ${alpha.id} with limit >= 40 was held within 8 seconds`)), 8000)
          checkChatHold = () => {
            if ([...heldChat.values()].some(({ limit }) => limit >= 40)) resolve()
          }
          checkChatHold()
        })
      } finally {
        clearTimeout(deadline)
        checkChatHold = undefined
      }
    }
    async function releaseChat() {
      holdingChat = false
      const requests = [...heldChat.values()]
      heldChat.clear()
      await Promise.all(requests.map(({ finish }) => finish(true)))
    }
    page.on('requestfailed', request => {
      const held = heldChat.get(request)
      if (!held) return
      heldChat.delete(request)
      void held.finish(false)
    })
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
      if (url.pathname === tallImagePath) return route.fulfill({
        contentType: 'image/svg+xml',
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="3000" viewBox="0 0 1000 3000"><rect width="1000" height="3000" fill="#888"/></svg>',
      })
      if (url.pathname === livePath) return route.fulfill({ contentType: 'text/html', body: `<!doctype html><title>${terminalTitle}</title>` })
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? store.get() : store.post(request.postDataJSON()) })
        if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        const pane = panes.find(pane => pane.id === url.searchParams.get('session')) ?? alpha
        const responses = {
          reminders: emptyApiFixtures.reminders,
          undo: emptyApiFixtures.undo,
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
        if (holdingChat && endpoint === 'chat' && url.searchParams.get('session') === alpha.id) {
          if (request.failure()) return route.abort('aborted').catch(() => {})
          return new Promise(resolve => {
            heldChat.set(request, {
              limit: Number(url.searchParams.get('limit')),
              finish(reply) {
                const handled = reply ? route.fulfill({ json: responses.chat }) : route.abort('aborted')
                // The app can abort the request before Playwright handles the route.
                const settled = handled.catch(() => {})
                resolve(settled)
                return settled
              },
            })
            checkChatHold?.()
          })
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
    await layoutAt(page, startWidth, touch)
    const chat = page.locator(selectedChat)
    await chat.waitFor()
    try {
      await run({ page, chat, frameLoads, prefsWrites, desk, holdChat, releaseChat })
    } finally {
      await releaseChat()
    }
    assert.deepEqual(errors, [], 'No uncaught browser exceptions')
  } finally {
    await context.close()
  }
}

async function terminalReady(page, selector = selectedChat) {
  await page.locator(`${selector} iframe[title="Live terminal"]`).waitFor()
  await page.waitForFunction(({ selector, title }) => {
    const frame = document.querySelector(`${selector} iframe[title="Live terminal"]`)
    return frame?.contentDocument?.title === title
  }, { selector, title: terminalTitle })
}

async function markTerminal(page, chat, selector) {
  await chat.getByRole('button', { name: 'Open terminal', exact: true }).click()
  await terminalReady(page, selector)
  return chat.evaluate(panel => {
    panel.__b505 = 1
    const frame = panel.querySelector('iframe[title="Live terminal"]')
    frame.contentWindow.__b505 = 1
    return new URL(frame.src).searchParams.get('arg')
  })
}

async function terminalCross(page, chat, width, touch = false) {
  await cross(page, width, touch)
  await terminalReady(page)
  return terminalMarkers(chat)
}

function terminalMarkers(chat) {
  return chat.evaluate(panel => ({
    width: innerWidth,
    chat: panel.__b505 === 1,
    frame: panel.querySelector('iframe[title="Live terminal"]')?.contentWindow.__b505 === 1,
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

async function measureWhenReady(page, measure, expected, options = {}) {
  const args = { selector: selectedChat, ...options }
  try {
    const result = await page.waitForFunction(measure, { ...args, expected })
    return await result.jsonValue()
  } catch (error) {
    if (error.name !== 'TimeoutError') throw error
    // Report the rendered state in the assertion if it never reached the expected state.
    return page.evaluate(measure, args)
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

// Chat records the reading position in an animation frame after the scroll event, and only while the width is unchanged
// (Chat.tsx rememberReadingPosition). Wait for that frame, so the next resize cannot land in the same frame as the scroll.
async function scrollToReadingTarget(target, offset) {
  const width = await target.evaluate((element, offset) => {
    const view = element.closest('.chat-scroll')
    const before = view.scrollTop
    window.__b505Scrolled = false
    // React added its scroll listener at mount, so its frame callback is queued before this one.
    view.addEventListener('scroll', () => requestAnimationFrame(() => { window.__b505Scrolled = true }), { once: true })
    view.scrollTop += element.getBoundingClientRect().top - view.getBoundingClientRect().top - offset
    if (view.scrollTop === before) throw new Error(`The reading target is already at ${offset}px, so no scroll event follows`)
    return innerWidth
  }, offset)
  await target.page().waitForFunction(() => window.__b505Scrolled)
  return width
}

async function assertReadingPosition({ page, holdChat, releaseChat }, chat, id, widths, touch = false) {
  const row = chat.locator(`.chat-page [data-msg-id="${id}"]`)
  const offset = -12
  await holdChat()
  const width = await scrollToReadingTarget(row, offset)
  const saved = await measureWhenReady(page, readingState, { width, id, offset })
  await releaseChat()
  assert.ok(saved?.bottomGap >= 90, `Reading fixture starts above the bottom: ${JSON.stringify(saved)}`)
  assert.ok(saved.id === id && saved.offset !== 0 && Math.abs(saved.offset - offset) <= 2,
    `Reading fixture starts at ${id} with a non-zero offset: ${JSON.stringify(saved)}`)
  let previousWidth = saved.viewWidth
  for (const width of widths) {
    await cross(page, width, touch)
    const state = await measureWhenReady(page, readingState, { width, id, offset: saved.offset, previousWidth })
    assert.ok(state?.width === width && state.viewWidth !== previousWidth && state.id === id && Math.abs(state.offset - saved.offset) <= 2,
      `At ${width}px expected ${id} at offset ${saved.offset}px: ${JSON.stringify(state)}`)
    previousWidth = state.viewWidth
  }
  console.log(`  ${[width, ...widths].join(' → ')}: ${id} stayed first, within 2px of offset ${saved.offset}px`)
}

function longReplyState({ selector, id, paragraph, marker, offset, expected }) {
  const view = document.querySelector(`${selector} .chat-page .chat-scroll`)
  if (!view) return null
  const top = view.getBoundingClientRect().top
  const firstRow = [...view.querySelectorAll('[data-msg-id]')].find(element => {
    const rect = element.getBoundingClientRect()
    return rect.height > 0 && rect.bottom > top
  })
  const row = view.querySelector(`[data-msg-id="${id}"]`)
  const paragraphs = [...(row?.querySelectorAll('p') ?? [])]
  const firstParagraph = paragraphs.findIndex(element => element.getBoundingClientRect().bottom > top)
  const target = marker
    ? [...(paragraphs[0]?.querySelectorAll('strong') ?? [])].find(element => element.textContent === marker)
    : paragraphs[firstParagraph]
  const lineHeight = paragraphs[0] ? parseFloat(getComputedStyle(paragraphs[0]).lineHeight) : null
  const state = {
    width: innerWidth, viewWidth: view.clientWidth, id: firstRow?.dataset.msgId ?? null, paragraph: firstParagraph + 1,
    offset: target ? target.getBoundingClientRect().top - top : null, lineHeight,
    bottomGap: view.scrollHeight - view.scrollTop - view.clientHeight,
    jump: !!view.parentElement.querySelector('.jump-button'),
  }
  state.inPlace = state.offset !== null && state.offset >= offset - 2 && (marker
    ? state.lineHeight !== null && state.offset <= offset + state.lineHeight + 2
    : state.id === id && state.paragraph === paragraph && state.offset <= offset + 2)
  state.readyToResize = state.inPlace && Math.abs(state.offset - offset) <= 2 && state.bottomGap >= 90 && state.jump
  const ready = !expected || (state.width === expected.width && (expected.previousWidth === undefined
    ? state.readyToResize : state.inPlace && state.viewWidth !== expected.previousWidth))
  return ready ? state : null
}

async function assertLongReadingPosition({ page, holdChat, releaseChat }, target, options) {
  await holdChat()
  const width = await scrollToReadingTarget(target, options.offset)
  const saved = await measureWhenReady(page, longReplyState, { width }, options)
  await releaseChat()
  const label = options.marker ?? `${options.id} paragraph ${options.paragraph}`
  assert.ok(saved?.width === width && saved.readyToResize,
    `Reading fixture starts at ${label}, offset ${options.offset}px, with a bottom gap of at least 90px and the jump button: ${JSON.stringify(saved)}`)
  let previousWidth = saved.viewWidth
  const widths = [899, 900, 800, 1280]
  for (const width of widths) {
    await cross(page, width)
    const state = await measureWhenReady(page, longReplyState, { width, previousWidth }, options)
    assert.ok(state?.width === width && state.viewWidth !== previousWidth && state.inPlace,
      `At ${width}px expected ${label} at offset ${options.offset}px (tolerance 2px${options.marker ? ' plus one line below' : ''}): ${JSON.stringify(state)}`)
    previousWidth = state.viewWidth
  }
  console.log(`  ${[width, ...widths].join(' → ')}: ${label} kept the reading position`)
}

async function longReply(browser) {
  await fixture(browser, async controls => {
    const { page } = controls
    // .chat-peek holds a swipe preview of the neighbor tab with the same messages; only .chat-page is the open chat.
    const focused = page.locator(`.workspace .slot.focused[data-slot="1"] ${selectedChat} .chat-page`)
    const paragraphs = focused.locator('[data-msg-id="message-25"] p')
    const longParagraph = focused.locator('[data-msg-id="message-27"] p')
    await longParagraph.getByText('mark-200', { exact: true }).waitFor({ state: 'attached' })
    const rendered = { paragraphs: await paragraphs.count(), longParagraph: await longParagraph.count(),
      markers: await longParagraph.locator('strong').count() }
    assert.deepEqual(rendered, { paragraphs: 60, longParagraph: 1, markers: 200 },
      `Expected 60 paragraphs in message-25 and one paragraph with 200 bold markers in message-27: ${JSON.stringify(rendered)}`)

    await assertLongReadingPosition(controls, paragraphs.nth(39), { id: 'message-25', paragraph: 40, offset: -6 })
    await cross(page, 900)
    const marker = longParagraph.getByText('mark-150', { exact: true })
    await assertLongReadingPosition(controls, marker, { id: 'message-27', marker: 'mark-150', offset: -4 })
  }, { deskPanes: [beta, alpha], startWidth: 900, transcript: longReplies })
}

function tallImageState({ selector, expected }) {
  const view = document.querySelector(`${selector} .chat-page .chat-scroll`)
  const row = view?.querySelector('[data-msg-id="message-25"]')
  const image = row?.querySelector('img')
  const caption = row && [...row.querySelectorAll('p')].at(-1)
  if (!image || !caption) return null
  const top = view.getBoundingClientRect().top
  const rect = image.getBoundingClientRect()
  const state = {
    width: innerWidth, viewWidth: view.clientWidth, imageTop: rect.top - top, imageHeight: rect.height,
    captionTop: caption.getBoundingClientRect().top - top, viewHeight: view.clientHeight,
    bottomGap: view.scrollHeight - view.clientHeight - view.scrollTop,
    jump: !!view.parentElement.querySelector('.jump-button'),
  }
  const ready = !expected || (state.width === expected.width && (expected.previousWidth === undefined
    ? Math.abs(state.imageTop + 150) <= 2 && state.captionTop >= state.viewHeight && state.bottomGap >= 90 && state.jump
    : state.viewWidth !== expected.previousWidth && Math.abs(state.imageTop + 150 * state.imageHeight / expected.startHeight) <= 2))
  return ready ? state : null
}

async function tallImage(browser) {
  await fixture(browser, async ({ page, holdChat, releaseChat }) => {
    const selector = `${selectedChat} .chat-page [data-msg-id="message-25"] img`
    const image = page.locator(selector)
    await page.waitForFunction(selector => {
      const image = document.querySelector(selector)
      return image?.complete && image.naturalHeight === 3000
    }, selector)
    assert.equal(await image.getAttribute('src'), tallImagePath)

    await holdChat()
    const width = await scrollToReadingTarget(image, -150)
    const start = await measureWhenReady(page, tallImageState, { width })
    await releaseChat()
    assert.ok(start?.width === 899 && Math.abs(start.imageTop + 150) <= 2 && start.captionTop >= start.viewHeight
      && start.bottomGap >= 90 && start.jump, `Expected the view to start 150px inside the image with its caption below the view: ${JSON.stringify(start)}`)

    let previous = start
    // 899 and 800 px both cap the reading column, so the image keeps its height there. Each width below changes it.
    const widths = [900, 899, 700, 1280]
    const heights = [start.imageHeight]
    for (const width of widths) {
      await cross(page, width)
      const state = await measureWhenReady(page, tallImageState, { width, previousWidth: previous.viewWidth, startHeight: start.imageHeight })
      const expectedTop = -150 * state?.imageHeight / start.imageHeight
      assert.ok(state?.width === width && state.viewWidth !== previous.viewWidth && Math.abs(state.imageHeight - previous.imageHeight) > 4
        && Math.abs(state.imageTop - expectedTop) <= 2, `Expected the image height to change and its top to be ${expectedTop}px at ${width}px: ${JSON.stringify(state)}`)
      previous = state
      heights.push(state.imageHeight)
    }
    console.log(`  ${[width, ...widths].join(' → ')}: the image kept its proportional offset from -150px (rendered heights ${heights.join(' → ')}px)`)
  }, { deskPanes: [beta, alpha], startWidth: 899, transcript: tallImageReply })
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

async function assertWrappedCaret(page, input) {
  const draft = 'A long draft for the caret check. '.repeat(60) + 'internationalization '.repeat(16) + 'end of the line\n\nlast line'
  const positions = [...draft.matchAll(/internationalization/g)].map(({ index }) => ({ position: index + 2, kind: 'word' }))
  const hardBreak = draft.indexOf('\n')
  positions.push({ position: hardBreak, kind: 'before hard break' }, { position: hardBreak + 1, kind: 'empty line' })
  await assertCaretInView(page, input, { draft, positions, narrow: 560, label: 'Wrapped caret' })
}

function measureTextareaWrapping(element, prefixes = [element.value]) {
  const style = getComputedStyle(element)
  const width = parseFloat(style.width)
  const height = style.height
  const lineHeight = parseFloat(style.lineHeight)
  const clientWidth = element.clientWidth
  const borders = parseFloat(style.borderLeftWidth) + parseFloat(style.borderRightWidth)
  const scrollbar = element.offsetWidth - clientWidth - borders
  const roundedWidth = clientWidth + borders + scrollbar
  const cloneAt = width => {
    const clone = element.cloneNode(false)
    Object.assign(clone.style, { position: 'absolute', visibility: 'hidden', top: '0', left: '0', width, height })
    return clone
  }
  const fractional = cloneAt(style.width)
  const rounded = cloneAt(`${roundedWidth}px`)
  element.after(fractional, rounded)

  let first, seed = null, tried = 0
  for (const value of prefixes) {
    tried++
    fractional.value = rounded.value = value
    const heights = { fractionalHeight: fractional.scrollHeight, roundedHeight: rounded.scrollHeight }
    first ??= heights
    if (width === Math.round(width)) break
    if (Math.abs(heights.fractionalHeight - heights.roundedHeight) >= lineHeight / 2) {
      seed = tried
      break
    }
  }
  // The clone at the fractional width must wrap the whole value as the input does, or the search measured the wrong box.
  fractional.value = element.value
  const valueHeight = fractional.scrollHeight
  fractional.remove()
  rounded.remove()
  return { width, roundedWidth, clientWidth, lineHeight, scrollHeight: element.scrollHeight, valueHeight, first, seed, tried }
}

async function assertFractionalCaret(page, input) {
  const words = ['a', 'an', 'the', 'layout', 'is', 'wide', 'narrow', 'chat', 'window', 'keeps', 'its', 'place', 'when', 'text',
    'wraps', 'to', 'new', 'lines', 'of', 'different', 'lengths', 'and', 'widths', 'internationalization', 'ok']
  const candidates = Array.from({ length: 200 }, (_, index) => {
    let seed = index + 1
    const random = () => (seed = seed * 16807 % 2147483647) / 2147483647
    const draft = Array.from({ length: 400 }, () => words[Math.floor(random() * words.length)]).join(' ')
    const checkedWords = [...draft.matchAll(/\S+/g)].slice(-12)
    // A wrap difference before these words can affect every checked position.
    return { draft, prefix: draft.slice(0, checkedWords[0].index), checkedWords }
  })
  const narrow = 925
  await input.fill(candidates[0].draft)
  const wideWidth = await input.evaluate(element => element.offsetWidth)
  const waitForInputWidth = same => page.waitForFunction(({ selector, wideWidth, same }) => {
    const input = document.querySelector(`${selector} .chat-page .composer textarea`)
    return input && (input.offsetWidth === wideWidth) === same
  }, { selector: selectedChat, wideWidth, same })

  await cross(page, narrow)
  await waitForInputWidth(false)
  const search = await input.evaluate(measureTextareaWrapping, candidates.map(({ prefix }) => prefix))
  await cross(page, 1280)
  await waitForInputWidth(true)
  assert.ok(search.seed, `No fractional wrap difference before the checked words after ${search.tried} seed measurements. Seed 1: ${JSON.stringify(search)}`)

  const { draft, prefix, checkedWords } = candidates[search.seed - 1]
  const positions = checkedWords.map(({ index }) => ({ position: index + 1, kind: 'word' }))
  await assertCaretInView(page, input, { draft, positions, narrow, label: `Caret at a fractional input width, seed ${search.seed}`,
    check: measureTextareaWrapping, checkArg: [prefix] })
}

async function assertCaretInView(page, input, { draft, positions, narrow, label, check, checkArg }) {
  await input.fill(draft)
  const failures = []
  for (const { position, kind } of positions) {
    const wide = await input.evaluate((element, position) => {
      element.focus()
      element.setSelectionRange(position, position)
      element.scrollTop = element.scrollHeight
      const width = element.offsetWidth
      window.__b505CaretResized = false
      // The app's observer was created first and updates the caret before this observer runs.
      const observer = new ResizeObserver(() => {
        if (element.offsetWidth === width) return
        window.__b505CaretResized = true
        observer.disconnect()
      })
      observer.observe(element)
      return width
    }, position)
    await cross(page, narrow)
    await page.waitForFunction(() => window.__b505CaretResized)
    if (check) {
      // Precondition on the live input: a fractional width, a clone that wraps the draft as the input does, and a text
      // before the checked words that wraps differently at the rounded width.
      const state = await input.evaluate(check, checkArg)
      assert.ok(state.width !== Math.round(state.width) && Math.abs(state.scrollHeight - state.valueHeight) < state.lineHeight / 2
        && state.seed === 1,
        `At ${narrow}px the precondition of this check does not hold: ${JSON.stringify(state)}`)
    }
    const before = await input.evaluate(element => element.scrollTop)
    const empty = kind === 'empty line'
    if (empty) await page.keyboard.type('x')
    else await page.keyboard.press(kind === 'word' ? 'ArrowRight' : 'ArrowLeft')
    const after = await input.evaluate(element => element.scrollTop)
    await page.keyboard.press(empty ? 'Backspace' : kind === 'word' ? 'ArrowLeft' : 'ArrowRight')
    const draftRestored = !empty || await input.inputValue() === draft
    if (Math.abs(after - before) > 1 || !draftRestored) failures.push({ position, kind, before, after, draftRestored })
    await cross(page, 1280)
    await page.waitForFunction(({ selector, width }) =>
      document.querySelector(`${selector} .chat-page .composer textarea`)?.offsetWidth === width, { selector: selectedChat, width: wide })
  }
  console.log(`  ${label} (1280 → ${narrow}): ${positions.length} positions checked, ${failures.length} failed`)
  assert.deepEqual(failures, [], `Expected at most 1px of scroll after moving the caret and the original draft after Backspace: ${JSON.stringify(failures)}`)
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
  await fixture(browser, async controls => {
    const { page, chat } = controls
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

    await assertReadingPosition(controls, chat, 'message-19', [800, 560, 1100, 1280])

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
    await assertWrappedCaret(page, input)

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
  await fixture(browser, async controls => {
    const { page, chat, frameLoads, prefsWrites, desk } = controls
    const selectedSlot = '.workspace .slot.focused[data-slot="1"]'
    await page.locator(`${selectedSlot} ${selectedChat}`).waitFor()
    assert.deepEqual(await visibleChats(page), [beta.id, alpha.id])
    const saved = async () => {
      const { prefs, pending } = await prefsSettled(page)
      return { desk: prefs.layout.desks[session], pending: Object.keys(pending) }
    }
    const arg = await markTerminal(page, chat)
    const writesBefore = prefsWrites.length
    const narrow = await terminalCross(page, chat, 800)
    const shown = await visibleChats(page)
    await assertSlotHidden(page.locator(betaChat))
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
    await assertReadingPosition(controls, page.locator(`${selectedSlot} ${selectedChat}`), 'message-25', [899, 900, 800, 1280])
    await assertFractionalCaret(page, page.locator(`${selectedSlot} ${selectedChat} .chat-page .composer textarea`))
  }, { deskPanes: [beta, alpha], transcript: messages })
}

function visibleChats(page) {
  return page.locator('.chat-panel').evaluateAll(panels =>
    panels.filter(panel => panel.getClientRects().length > 0).map(panel => panel.dataset.pane))
}

async function assertSlotHidden(chat) {
  await chat.waitFor({ state: 'attached' })
  assert.equal(await chat.evaluate(panel => getComputedStyle(panel.parentElement).display), 'none')
}

async function focusAlpha(page) {
  // Opening Beta's terminal or working in its composer focuses slot 0.
  await page.keyboard.press('Alt+2')
  await page.locator(`.slot.focused[data-slot="1"] > ${selectedChat}`).waitFor()
}

async function heldSlot(browser) {
  await fixture(browser, async ({ page, frameLoads }) => {
    const chat = page.locator(betaChat)
    const arg = await markTerminal(page, chat, betaChat)
    await focusAlpha(page)
    await cross(page, 800)
    await assertSlotHidden(chat)
    assert.deepEqual(await visibleChats(page), [alpha.id])
    const narrow = await terminalMarkers(chat)
    await cross(page, 1280)
    await terminalReady(page, betaChat)
    assertTerminal(frameLoads, arg, [narrow, await terminalMarkers(chat)])

    // Chat and terminal are alternate views. Repeat the crossing with the composer and message list mounted.
    await chat.getByRole('button', { name: 'Back to chat', exact: true }).click()
    await chat.locator('.chat-page .chat-scroll > .messages').getByText(/^Message 40\./).waitFor({ state: 'attached' })
    const input = chat.locator('form.composer textarea')
    const scroll = chat.locator('.chat-page .chat-scroll')
    const draft = 'Keep Beta’s draft while this slot is hidden.'
    await input.fill(draft)
    await input.evaluate(element => { element.__b693 = 1 })
    const top = await scroll.evaluate(element => {
      const max = element.scrollHeight - element.clientHeight
      if (max <= 0) throw new Error('Beta’s fixture conversation must scroll')
      element.scrollTop = max / 2
      return element.scrollTop
    })
    await focusAlpha(page)
    await cross(page, 800)
    await assertSlotHidden(chat)
    assert.deepEqual(await visibleChats(page), [alpha.id])
    await cross(page, 1280)
    await chat.waitFor()
    assert.equal(await chat.evaluate(element => element.__b505), 1, 'Beta’s panel survives both crossings')
    assert.equal(await input.evaluate(element => element.__b693), 1, 'Beta’s composer node survives')
    assert.equal(await input.inputValue(), draft)
    const restored = await scroll.evaluate(element => element.scrollTop)
    assert.ok(Math.abs(restored - top) <= 2, `Beta’s scrollTop changed from ${top} to ${restored}`)
    console.log('  Beta’s frame loaded once. Its panel, composer, draft and middle scroll position survived.')
  }, { deskPanes: [beta, alpha], transcript: messages })
}

async function heldSlotTyping(browser) {
  await fixture(browser, async ({ page, chat }) => {
    const input = chat.locator('form.composer textarea')
    for (const width of [800, 320]) {
      await cross(page, width)
      await assertSlotHidden(page.locator(betaChat))
      const first = await page.locator('form.composer textarea').first().evaluate(element => element.closest('.chat-panel').dataset.pane)
      assert.equal(first, beta.id, 'The hidden composer comes first in the DOM')
      await page.evaluate(() => document.activeElement.blur())
      await page.keyboard.press('a')
      assert.ok(await input.evaluate(element => element === document.activeElement), `Typing at ${width}px focuses Alpha’s composer`)
    }
    console.log('  At 800px and 320px, a printable key focused Alpha’s composer with Beta first in the DOM.')
  }, { deskPanes: [beta, alpha] })
}

async function heldPanelColumn(browser) {
  await fixture(browser, async ({ page }) => {
    const column = page.locator('aside.panel-column')
    const chat = column.locator(betaChat)
    await chat.waitFor()
    await chat.evaluate(element => { element.__b693 = 1 })
    await cross(page, 800)
    await chat.waitFor({ state: 'attached' })
    assert.equal(await column.evaluate(aside => getComputedStyle(aside).display), 'none')
    await cross(page, 1280)
    await chat.waitFor()
    assert.equal(await chat.evaluate(element => element.__b693), 1, 'The side chat node survives')
    console.log('  The side chat stayed mounted while the column computed display: none at 800px.')
  }, { panels: { cols: [{ items: [{ id: 'side-1', kind: 'chat', pane: beta.id }] }] } })
}

async function neverWide(browser) {
  await fixture(browser, async ({ page }) => {
    assert.equal(await page.locator('.chat-panel').count(), 1)
    assert.equal(await page.locator(betaChat).count(), 0)
    assert.equal(await page.locator('.panel-column').count(), 0)
    console.log('  A page opened at 800px mounted only Alpha’s chat.')
  }, { deskPanes: [beta, alpha], startWidth: 800,
    panels: { cols: [{ items: [{ id: 'side-1', kind: 'chat', pane: beta.id }] }] } })
}

async function zoomedSlot(browser) {
  await fixture(browser, async ({ page }) => {
    const chat = page.locator(betaChat)
    await chat.waitFor()
    await chat.evaluate(element => { element.__b693 = 1 })
    await page.keyboard.press('Alt+z')
    await page.locator('.workspace .slots.single').waitFor()
    await assertSlotHidden(chat)
    assert.deepEqual(await visibleChats(page), [alpha.id])
    await page.keyboard.press('Alt+z')
    await page.locator('.workspace .slots.multi').waitFor()
    await chat.waitFor()
    assert.equal(await chat.evaluate(element => element.__b693), 1, 'Beta’s panel survives zoom and unzoom')
    console.log('  Zoom hid Beta’s slot, and unzoom restored the same node.')
  }, { deskPanes: [beta, alpha] })
}

async function heldSlotSeen(browser) {
  const finished = beta.finished
  try {
    await fixture(browser, async ({ page }) => {
      const seenBeta = () => page.evaluate(id => JSON.parse(localStorage.getItem('tmux-chat.prefs.v1')).seen?.[id] ?? 0, beta.id)
      // Two session polls that carry the new turn: the app has read it at least once before the check.
      const twoPolls = async value => {
        for (let poll = 0; poll < 2; poll++) {
          await page.waitForResponse(async response => new URL(response.url()).pathname === '/mobile/api/sessions'
            && (await response.json().catch(() => null))?.sessions?.some(pane => pane.id === beta.id && pane.finished === value), { timeout: 12000 })
        }
      }
      // seen stores the time (in seconds) a chat showed. The turn finishes after every earlier stamp.
      const finishWhileHeld = async (label, show) => {
        const value = Math.ceil(Date.now() / 1000) + 1
        beta.finished = value
        await twoPolls(value)
        assert.ok(await seenBeta() < value, `${label}: a turn that finished in the held slot is not seen yet`)
        await show()
        await page.waitForFunction(({ id, value }) => (JSON.parse(localStorage.getItem('tmux-chat.prefs.v1')).seen?.[id] ?? 0) >= value, { id: beta.id, value })
      }
      await cross(page, 800)
      await assertSlotHidden(page.locator(betaChat))
      await finishWhileHeld('At 800px', () => cross(page, 1280))
      await page.keyboard.press('Alt+z')
      await page.locator('.workspace .slots.single').waitFor()
      await assertSlotHidden(page.locator(betaChat))
      await finishWhileHeld('Zoomed', async () => {
        await page.keyboard.press('Alt+z')
        await page.locator('.workspace .slots.multi').waitFor()
      })
      console.log('  A turn that finished in the held slot stayed unseen until 800 → 1280 and until unzoom showed it.')
    }, { deskPanes: [beta, alpha] })
  } finally {
    beta.finished = finished
  }
}

async function heldSlotNotWatched(browser) {
  await fixture(browser, async ({ page }) => {
    const betaRequests = []
    page.on('request', request => {
      const url = new URL(request.url())
      if (url.searchParams.get('session') !== beta.id) return
      if (url.pathname === '/mobile/api/chat') betaRequests.push(url.searchParams.get('watch') === '1' ? 'watch' : 'poll')
      if (url.pathname === '/mobile/api/stream') betaRequests.push('stream')
    })
    const alphaPoll = () => page.waitForRequest(request => {
      const url = new URL(request.url())
      return url.pathname === '/mobile/api/chat' && url.searchParams.get('session') === alpha.id
    })
    const betaRequest = kind => page.waitForRequest(request => {
      const url = new URL(request.url())
      return url.pathname === '/mobile/api/chat' && url.searchParams.get('session') === beta.id
        && (url.searchParams.get('watch') === '1') === (kind === 'watch')
    })
    // The server counts watch=1 and an open stream as watching; push.py then sends no notification for that chat.
    const unwatched = betaRequest('poll')
    await cross(page, 800)
    await assertSlotHidden(page.locator(betaChat))
    await unwatched
    const from = betaRequests.length
    // Alpha polls every 1.5 s: three of its polls without a Beta watch or stream.
    for (let poll = 0; poll < 3; poll++) await alphaPoll()
    assert.deepEqual(betaRequests.slice(from).filter(kind => kind !== 'poll'), [], 'The held chat neither watches nor streams')
    const watched = betaRequest('watch')
    await cross(page, 1280)
    await watched
    console.log('  At 800px the held chat polled without watch=1 or a stream; at 1280px it watched again.')
  }, { deskPanes: [beta, alpha] })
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
    const top = page.locator('.desktop-top-tabs[data-wco*="r"]')
    await top.waitFor()
    assert.equal(await top.evaluate(el => getComputedStyle(el).getPropertyValue('--wco-r')), '138px')
    const shellGeometry = await page.locator('.workspace').evaluate(el => ({
      chatTop: el.getBoundingClientRect().top,
      controlsBottom: navigator.windowControlsOverlay.getTitlebarAreaRect().bottom,
    }))
    assert.ok(shellGeometry.chatTop >= shellGeometry.controlsBottom, JSON.stringify(shellGeometry))
    assert.equal(await page.locator('.workspace[data-wco]').count(), 0, 'The desktop workspace starts below the controls')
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

async function compactCrossing(browser, { recentStrip, touch = false }) {
  // TABLET_NARROW stays in the tablet shell down to 744 px on coarse pointers, so touch crosses below 744 px.
  const [startWidth, narrow] = touch ? [1180, 700] : [1366, 800]
  await fixture(browser, async controls => {
    const { page, chat, frameLoads } = controls
    const input = chat.locator('.composer textarea')
    const row = page.locator('.recent-tabs-row')
    const showsStrip = recentStrip
    assert.equal(await row.count(), Number(showsStrip), `Unexpected strip count at ${startWidth}px (${touch ? 'touch' : 'mouse'})`)
    const draft = 'Keep this compact-shell draft.'
    await input.fill(draft)
    await input.evaluate(element => { element.__compactDraft = true })
    await assertReadingPosition(controls, chat, 'message-19', [narrow, startWidth], touch)
    assert.equal(await input.inputValue(), draft)
    assert.equal(await input.evaluate(element => element.__compactDraft), true, 'The composer survives the resize')

    const arg = await markTerminal(page, chat)
    const before = await terminalCross(page, chat, narrow, touch)
    assert.equal(await row.count(), 0, 'Bare mode has no strip')
    const after = await terminalCross(page, chat, startWidth, touch)
    assert.equal(await row.count(), Number(showsStrip))
    assertTerminal(frameLoads, arg, [before, after])
    await chat.getByRole('button', { name: 'Back to chat', exact: true }).click()
    assert.equal(await input.inputValue(), draft)
    console.log(`  ${startWidth} → ${narrow} → ${startWidth}: composer and reading position kept, 1 terminal load, draft restored`)
  }, { startWidth, recentStrip, touch, transcript: messages })
}

async function main() {
  // TETHER_CDP_URL selects the shared browser. Otherwise use local headless Chromium.
  const browser = await getBrowser({ local: !process.env.TETHER_CDP_URL })
  const cases = [
    ['Single pane terminal', singlePane],
    ['Chat draft, focus, caret and scroll', chatState],
    ['Selected terminal in slot index 1 of a split desk', splitDesk],
    ['Held slot terminal, composer and scroll', heldSlot],
    ['Typing with a held composer first in the DOM', heldSlotTyping],
    ['Held side chat panel', heldPanelColumn],
    ['Narrow start mounts no held slots or panel column', neverWide],
    ['Zoom holds the other slot', zoomedSlot],
    ['A held slot marks no turn seen until it shows', heldSlotSeen],
    ['A held chat does not count as watched', heldSlotNotWatched],
    ['Reading position in two long replies', longReply],
    ['Reading position in a tall image', tallImage],
    ['Window Controls Overlay through the bare wrappers', windowControls],
    ['Compact shell crossing with the strip off', browser => compactCrossing(browser, { recentStrip: false })],
    ['Compact shell crossing with the strip on', browser => compactCrossing(browser, { recentStrip: true })],
    ['Touch shell crossing with the strip on', browser => compactCrossing(browser, { recentStrip: true, touch: true })],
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
