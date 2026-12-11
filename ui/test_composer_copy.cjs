// Selecting or copying text in a chat message, in the composer, or with a Copy button must not make
// the compact composer expand or shrink and jump the layout under the pointer or finger.
// Every API request stays in this page's fixtures; no terminal is touched.
const assert = require('node:assert/strict')
const http = require('node:http'), fs = require('node:fs/promises'), path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
const pane = (id, name) => ({ id, tmux_session: '$1', label: `project:0.${id.slice(1)}`, pane_name: name, agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: `t${id.slice(1)}`, approval: null, ask: null })

const longMessages = []
for (let i = 1; i <= 12; i++) {
  longMessages.push({ id: `u${i}`, role: 'user', text: `Question number ${i} asking about something specific.`, time: new Date().toISOString() })
  longMessages.push({
    id: `a${i}`,
    role: 'assistant',
    text: `Answer number ${i}: alpha bravo charlie delta echo foxtrot unique_token_${i} golf hotel.\n\n\`\`\`bash\necho answer_${i}\n\`\`\`\n\n> Quoted line ${i} to copy\n\nClosing line for answer ${i}.`,
    time: new Date().toISOString(),
  })
}

const fixture = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  reminders: emptyApiFixtures.reminders,
  sessions: { sessions: [pane('%1', 'Deploy fix'), pane('%2', 'Docs pass')], default_thread: 't1' },
  chat: { messages: longMessages, busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, stream: {}, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: true, available: true, reason: '', agents: [], asks: [] }, 'browser/tabs': { tabs: [] },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
  undo: { entries: [], next_undo: null, next_redo: null, next_undo_label: null, next_redo_label: null },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
}

async function openFixture(browser, { viewport, hasTouch, noClipboard = false, prefsInit = {} }) {
  const server = http.createServer((q, r) => { r.writeHead(404); r.end() })
  await new Promise(r => server.listen(0, '127.0.0.1', r))
  const origin = `http://localhost:${server.address().port}`
  const context = await browser.newContext({ viewport, hasTouch, isMobile: hasTouch })
  const page = await context.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.routeWebSocket('**/*', socket => socket.close())
  const prefs = prefsStore({ prefs: prefsInit })
  await page.route('**/*', async route => {
    const url = new URL(route.request().url())
    if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
    if (url.pathname.startsWith('/mobile/api/')) {
      const ep = url.pathname.slice(12)
      if (ep === 'prefs') return route.fulfill({ json: route.request().method() === 'GET' ? prefs.get() : prefs.post(route.request().postDataJSON()) })
      if (route.request().method() === 'POST') return route.fulfill({ json: {} })
      if (ep === 'stream') return route.fulfill({ status: 204, body: '' })
      if (ep.startsWith('chat')) {
        const session = url.searchParams.get('session')
        return route.fulfill({ json: session === '%2' ? { ...fixture.chat, thread: 't2', session: '%2' } : fixture.chat })
      }
      if (ep === 'feedback') return route.fulfill({ json: { ratings: {} } })
      return route.fulfill({ json: fixture[ep] || {} })
    }
    if (url.pathname.startsWith('/chat/')) {
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.join(DIST, decodeURIComponent(url.pathname.slice(5)))
      try { return await route.fulfill({ body: await fs.readFile(file), contentType: MIME[path.extname(file)] || 'application/octet-stream' }) } catch { return route.fulfill({ status: 404, body: '' }) }
    }
    return route.abort()
  })
  await page.addInitScript(({ noClipboard, prefsInit }) => {
    localStorage.clear()
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'system', voiceOff: true, voiceSound: false, ...prefsInit }))
    window.__copied = []
    if (noClipboard) {
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined })
    } else {
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async text => { window.__copied.push(text) } } })
    }
  }, { noClipboard, prefsInit })
  await page.goto(`${origin}/chat/?session=%251`)
  await page.locator('.chat-page form.composer textarea').first().waitFor()
  await page.locator('.chat-page .assistant-message .message-actions').last().waitFor()

  const attachWatcher = async (selector = '.chat-page form.composer') => {
    await page.evaluate(sel => {
      const form = document.querySelector(sel)
      window.__composerChanges = []
      const record = () => window.__composerChanges.push({
        compact: form.classList.contains('compact'),
        height: Math.round(form.getBoundingClientRect().height),
      })
      if (window.__composerObserver) window.__composerObserver.disconnect()
      window.__composerObserver = new MutationObserver(record)
      window.__composerObserver.observe(form, { attributes: true, attributeFilter: ['class'] })
    }, selector)
  }
  const drainChanges = () => page.evaluate(() => window.__composerChanges.splice(0))
  const copiedCount = () => page.evaluate(() => window.__copied.length)

  return { server, context, page, errors, attachWatcher, drainChanges, copiedCount }
}

async function testPhoneTouch(browser, width, height, keyboardHeight) {
  // 1. HTTPS phone: Copy buttons (message, code, quote) while idle and while focused (and with keyboard open).
  {
    const { server, context, page, errors, attachWatcher, drainChanges, copiedCount } = await openFixture(browser, {
      viewport: { width, height }, hasTouch: true,
    })
    try {
      const form = page.locator('.chat-page form.composer')
      const ta = form.locator('textarea')
      const lastMsg = page.locator('.chat-page .assistant-message').last()
      const copyMsg = lastMsg.locator('.message-actions button').first()
      const copyCode = lastMsg.locator('.code-copy')
      const copyQuote = lastMsg.locator('.quote-block .copy-chip')

      await page.waitForFunction(() => document.querySelector('.chat-page form.composer')?.classList.contains('compact'))
      await attachWatcher()

      // Tap Copy message when idle -> copies, composer stays compact.
      const idleBox = await copyMsg.boundingBox()
      await page.touchscreen.tap(idleBox.x + idleBox.width / 2, idleBox.y + idleBox.height / 2)
      await page.waitForFunction(() => window.__copied.length === 1)
      assert.deepEqual(await drainChanges(), [], `${width}px touch: idle Copy message must not expand/shrink composer`)

      // Real tap into composer opens it for typing.
      await ta.tap()
      await page.waitForFunction(() => !document.querySelector('.chat-page form.composer')?.classList.contains('compact') && !document.querySelector('.chat-page form.composer')?.hasAttribute('data-morph'))
      await drainChanges()

      // Tap Copy message while composer is focused (empty) -> copies on first tap, composer stays open (0 jump).
      const beforeMsg = await copyMsg.boundingBox()
      await page.touchscreen.tap(beforeMsg.x + beforeMsg.width / 2, beforeMsg.y + beforeMsg.height / 2)
      await page.waitForFunction(() => window.__copied.length === 2, null, { timeout: 2000 })
      const afterMsg = await copyMsg.boundingBox()
      assert.ok(Math.abs(afterMsg.y - beforeMsg.y) <= 1, `${width}px touch: Copy message button must not jump on tap (delta ${afterMsg.y - beforeMsg.y})`)
      assert.deepEqual(await drainChanges(), [], `${width}px touch: focused Copy message must not shrink/expand composer`)

      // Tap Copy quote while composer is focused -> copies on first tap, 0 composer changes.
      const beforeQuote = await copyQuote.boundingBox()
      await page.touchscreen.tap(beforeQuote.x + beforeQuote.width / 2, beforeQuote.y + beforeQuote.height / 2)
      await page.waitForFunction(() => window.__copied.length === 3, null, { timeout: 2000 })
      assert.deepEqual(await drainChanges(), [], `${width}px touch: focused Copy quote must not shrink/expand composer`)

      // Tap Copy code while composer is focused -> copies on first tap, 0 composer changes.
      const beforeCode = await copyCode.boundingBox()
      await page.touchscreen.tap(beforeCode.x + beforeCode.width / 2, beforeCode.y + beforeCode.height / 2)
      await page.waitForFunction(() => window.__copied.length === 4, null, { timeout: 2000 })
      assert.deepEqual(await drainChanges(), [], `${width}px touch: focused Copy code must not shrink/expand composer`)

      // With on-screen keyboard open (viewport shrinks): Copy message still copies on first tap and keeps focus.
      await page.setViewportSize({ width, height: keyboardHeight })
      await page.waitForFunction(() => document.documentElement.hasAttribute('data-keyboard'))
      await drainChanges()
      const kbBox = await copyMsg.boundingBox()
      await page.touchscreen.tap(kbBox.x + kbBox.width / 2, kbBox.y + kbBox.height / 2)
      await page.waitForFunction(() => window.__copied.length === 5, null, { timeout: 2000 })
      assert.deepEqual(await drainChanges(), [], `${width}px touch (keyboard): Copy message must not shrink/expand composer`)
      assert.equal(await ta.evaluate(el => el === document.activeElement), true, `${width}px touch (keyboard): composer keeps focus on Copy`)

      // Selecting and copying text in the composer itself keeps it open.
      await page.setViewportSize({ width, height })
      await ta.fill('draft text to copy')
      await drainChanges()
      await ta.evaluate(el => el.setSelectionRange(0, 10))
      await page.keyboard.press('Control+c')
      assert.deepEqual(await drainChanges(), [], `${width}px touch: selecting/copying in composer must not jump`)
      assert.equal(await form.evaluate(el => el.classList.contains('compact')), false)

      assert.deepEqual(errors, [])
    } finally {
      await context.close()
      server.close()
    }
  }

  // 2. Plain HTTP fallback: SelectionCopy while composer is focused must not blur/shrink composer or wipe selection.
  {
    const { server, context, page, errors, attachWatcher, drainChanges } = await openFixture(browser, {
      viewport: { width, height }, hasTouch: true, noClipboard: true,
    })
    try {
      const ta = page.locator('.chat-page form.composer textarea')
      const lastPara = page.locator('.chat-page .assistant-message').last().locator('p').first()
      await ta.tap()
      await page.waitForFunction(() => !document.querySelector('.chat-page form.composer')?.classList.contains('compact') && !document.querySelector('.chat-page form.composer')?.hasAttribute('data-morph'))
      await attachWatcher()

      await lastPara.evaluate(el => {
        const range = document.createRange()
        range.selectNodeContents(el)
        const selection = window.getSelection()
        selection.removeAllRanges()
        selection.addRange(range)
      })
      const copyParaBtn = page.locator('.selection-copy button').first()
      await copyParaBtn.waitFor()
      const btnBox = await copyParaBtn.boundingBox()
      await page.touchscreen.tap(btnBox.x + btnBox.width / 2, btnBox.y + btnBox.height / 2)
      await page.waitForFunction(() => document.querySelector('.selection-copy button')?.getAttribute('aria-label') === 'Copied')
      assert.deepEqual(await drainChanges(), [], `${width}px HTTP: SelectionCopy must not shrink/expand composer`)
      const keptSelection = await page.evaluate(() => window.getSelection()?.toString() || '')
      assert.ok(keptSelection.includes('unique_token_12'), `${width}px HTTP: SelectionCopy must preserve active text selection`)
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
      server.close()
    }
  }
  console.log(`ok ${width}px touch: copy buttons, keyboard, selection copy, and composer selection keep composer steady`)
}

async function testDesktopMouse(browser) {
  // 1. Single-slot 1280px desktop: double-click, drag-select, clear selection, and Copy buttons.
  {
    const { server, context, page, errors, attachWatcher, drainChanges, copiedCount } = await openFixture(browser, {
      viewport: { width: 1280, height: 800 }, hasTouch: false,
    })
    try {
      const form = page.locator('.chat-page form.composer')
      const ta = form.locator('textarea')
      const lastMsg = page.locator('.chat-page .assistant-message').last()
      const lastPara = lastMsg.locator('p').first()
      const copyMsg = lastMsg.locator('.message-actions button').first()
      const copyCode = lastMsg.locator('.code-copy')

      await page.waitForFunction(() => document.querySelector('.chat-page form.composer')?.classList.contains('compact'))
      await attachWatcher()

      // Double-click a word in a chat message while composer is idle -> selects the word, 0 composer changes.
      const pBox = await lastPara.boundingBox()
      await page.mouse.dblclick(pBox.x + 120, pBox.y + 10, { delay: 80 })
      const dblSelected = await page.evaluate(() => (window.getSelection()?.toString() || '').trim())
      assert.ok(/^[A-Za-z0-9_]+$/.test(dblSelected), `1280px idle dblclick must select a word, got ${JSON.stringify(dblSelected)}`)
      assert.deepEqual(await drainChanges(), [], '1280px idle dblclick must not expand/shrink composer')

      // Click in the message to clear selection -> stays compact, 0 composer changes.
      await page.mouse.click(pBox.x + 10, pBox.y + 10)
      assert.equal(await page.evaluate(() => window.getSelection()?.isCollapsed), true)
      assert.deepEqual(await drainChanges(), [], '1280px click to clear selection must not expand composer')

      // Real click into composer opens it for typing.
      await ta.click()
      await page.waitForFunction(() => !document.querySelector('.chat-page form.composer')?.classList.contains('compact'))
      await drainChanges()

      // Click Copy message & Copy code while composer is focused (empty) -> copies on first click, 0 shift.
      const cbBefore = await copyMsg.boundingBox()
      await page.mouse.move(cbBefore.x + cbBefore.width / 2, cbBefore.y + cbBefore.height / 2)
      await page.mouse.down()
      const cbAfterDown = await copyMsg.boundingBox()
      await page.mouse.up()
      assert.equal(Math.round(cbAfterDown.y - cbBefore.y), 0, '1280px Copy message button must not shift on mousedown')
      await page.waitForFunction(() => window.__copied.length === 1, null, { timeout: 2000 })
      assert.deepEqual(await drainChanges(), [], '1280px focused Copy message must not shrink/expand composer')

      const ccBefore = await copyCode.boundingBox()
      await page.mouse.click(ccBefore.x + ccBefore.width / 2, ccBefore.y + ccBefore.height / 2)
      await page.waitForFunction(() => window.__copied.length === 2, null, { timeout: 2000 })
      assert.deepEqual(await drainChanges(), [], '1280px focused Copy code must not shrink/expand composer')

      // Drag-select in a chat message while composer is focused (empty) -> 0px shift on mousedown, selects text cleanly!
      const dragBox = await lastPara.boundingBox()
      await page.mouse.move(dragBox.x + 8, dragBox.y + 10)
      await page.mouse.down()
      const dragBoxAfterDown = await lastPara.boundingBox()
      assert.equal(Math.round(dragBoxAfterDown.y - dragBox.y), 0, '1280px message text must not shift on mousedown while composer is focused')
      await page.mouse.move(dragBox.x + 170, dragBox.y + 10, { steps: 6 })
      await page.mouse.up()
      const dragged = await page.evaluate(() => (window.getSelection()?.toString() || '').trim())
      assert.ok(dragged.length >= 8, `1280px drag-select while composer focused must select text, got ${JSON.stringify(dragged)}`)
      assert.deepEqual(await drainChanges(), [], '1280px drag-select must hold composer steady while selected')

      // Double-click a word while composer is focused (empty) -> 0px shift between click 1 and click 2, selects word!
      await ta.click()
      await page.waitForFunction(() => !document.querySelector('.chat-page form.composer')?.classList.contains('compact'))
      await drainChanges()
      const fBox = await lastPara.boundingBox()
      await page.mouse.dblclick(fBox.x + 120, fBox.y + 10, { delay: 100 })
      const focusedDbl = await page.evaluate(() => (window.getSelection()?.toString() || '').trim())
      assert.ok(/^[A-Za-z0-9_]+$/.test(focusedDbl), `1280px focused dblclick must select a word, got ${JSON.stringify(focusedDbl)}`)
      assert.deepEqual(await drainChanges(), [], '1280px focused dblclick must not shrink/expand composer')

      // Selecting and copying text in the composer itself keeps it expanded.
      await ta.click()
      await ta.fill('composer selection test')
      await drainChanges()
      await ta.evaluate(el => el.setSelectionRange(0, 8))
      await page.keyboard.press('Control+c')
      assert.deepEqual(await drainChanges(), [], '1280px selecting/copying in composer must not jump')
      assert.equal(await copiedCount(), 2)
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
      server.close()
    }
  }

  // 2. Multi-slot 1280px desktop: double-clicking a word in an unfocused slot activates the slot without expanding its composer.
  {
    const { server, context, page, errors, attachWatcher, drainChanges } = await openFixture(browser, {
      viewport: { width: 1280, height: 800 }, hasTouch: false,
      prefsInit: {
        selected: '%1',
        layout: {
          active: '$1',
          desktop: { count: 2, panes: ['%1', '%2'], focus: 0, cols: {}, row: 0.5, inbox: false, sidebar: false, stack: false },
          desks: { $1: { count: 2, panes: ['%1', '%2'], focus: 0, cols: {}, row: 0.5, inbox: false, sidebar: false, stack: false } },
        },
      },
    })
    try {
      await page.locator('.slot[data-slot="0"].focused').waitFor()
      const slot2 = page.locator('.slot[data-slot="1"]')
      const para2 = slot2.locator('.chat-page .assistant-message').last().locator('p').last()
      await para2.waitFor()
      await attachWatcher('.slot[data-slot="1"] .chat-page form.composer')
      const box2 = await para2.boundingBox()
      await page.mouse.dblclick(box2.x + 24, box2.y + box2.height / 2, { delay: 80 })
      await page.locator('.slot[data-slot="1"].focused').waitFor()
      const word = await page.evaluate(() => (window.getSelection()?.toString() || '').trim())
      assert.ok(/^[A-Za-z0-9_]+$/.test(word), `1280px unfocused slot dblclick must select a word, got ${JSON.stringify(word)}`)
      assert.deepEqual(await drainChanges(), [], '1280px unfocused slot dblclick must not expand composer')
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
      server.close()
    }
  }
  console.log('ok 1280px desktop: double-click, drag-select, clear selection, Copy buttons, and multi-slot copy keep composer steady')
}

async function main() {
  const browser = await getBrowser()
  try {
    await testPhoneTouch(browser, 320, 640, 380)
    await testPhoneTouch(browser, 390, 844, 544)
    await testDesktopMouse(browser)
    console.log('composer copy: all checks pass')
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error.stack || error.message); process.exitCode = 1 })
