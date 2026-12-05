// B699 / B706: follow layout changes at the bottom and preserve a reader's scroll across a chat poll.
const assert = require('node:assert/strict')
const path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const origin = 'http://127.0.0.1:5378'
const panes = ['Alpha', 'Beta'].map((name, i) => ({
  id: `%${i + 1}`, tmux_session: '$fixture', label: name, pane_name: name, agent: 'claude',
  dir: '/fixture', state: 'Idle', writable: true, thread: `thread-${i}`, approval: null, finished: 100,
}))
const [alpha, beta] = panes
const chat = id => `.chat-panel[data-pane="${id}"]`
const scroll = `${chat(alpha.id)} .chat-page .chat-scroll`
const jump = 'Jump to latest message'
const messages = Array.from({ length: 24 }, (_, i) => ({
  id: `message-${i}`, role: i % 2 ? 'assistant' : 'user',
  text: `Message ${i + 1}. ${'A transcript with enough text to scroll at both widths. '.repeat(4)}`,
}))
const newMessage = { id: 'new-message', role: 'user', text: 'A new message. '.repeat(65).trim() }

async function fixture(browser, width, height, run) {
  const context = await browser.newContext({ viewport: { width, height }, hasTouch: width === 320, serviceWorkers: 'block', reducedMotion: 'reduce' })
  try {
    const page = await context.newPage()
    page.setDefaultTimeout(8000)
    const errors = []
    const prefs = {
      selected: alpha.id, voiceOff: true, uiUsage: false, attention: false, agentBubble: false,
      seen: { [alpha.id]: 110, [beta.id]: 110 },
      layout: { desktop: { sidebar: false, inbox: false }, active: alpha.tmux_session,
        desks: { [alpha.tmux_session]: { count: 1, panes: [alpha.id], focus: 0 } } },
    }
    const store = prefsStore({ prefs })
    let nextPoll, update = false, append = false
    page.on('pageerror', error => errors.push(error.stack))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? store.get() : store.post(request.postDataJSON()) })
        if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        if (endpoint === 'chat') {
          const pane = url.searchParams.get('session') === beta.id ? beta : alpha
          if (pane === alpha && nextPoll && url.searchParams.has('watch')) {
            const { arrived, release } = nextPoll
            nextPoll = undefined
            arrived()
            await release
          }
          return route.fulfill({ json: {
            ...pane, session: pane.id, version: update ? 'next' : 'initial', busy: false, earlier: 0, limit: 40,
            messages: pane === beta ? [messages[0]] : append ? [...messages, newMessage] : messages,
            login_result: { phase: 'done', message: update ? 'Fixture poll rendered' : 'Fixture ready' },
          } })
        }
        const responses = {
          ...emptyApiFixtures, sessions: { sessions: panes, default_thread: alpha.thread }, footer: { observed: true },
          'work/board': { revision: 1, projects: [], items: [], stages: [] }, 'side-shells': { shells: [] },
          subagents: { main: {}, agents: [], tasks: [] },
          'codex-runs': { runs: [] },
          'browser/agents': { enabled: false, available: false, agents: [], asks: [] },
          'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
        }
        return route.fulfill({ json: responses[endpoint] ?? {} })
      }
      if (!url.pathname.startsWith('/chat/') || url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404 })
      const file = path.resolve(dist, url.pathname.slice('/chat/'.length) || 'index.html')
      assert.ok(file.startsWith(dist + path.sep))
      return route.fulfill({ path: file })
    })
    await page.addInitScript(prefs => {
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(prefs))
    }, prefs)
    await page.goto(`${origin}/chat/?session=${encodeURIComponent(alpha.id)}`)
    await page.locator(`${scroll} [data-msg-id="${messages.at(-1).id}"]`).waitFor()
    await frames(page)
    await page.locator(scroll).evaluate(view => {
      view.scrollTop = view.scrollHeight
      view.dispatchEvent(new Event('scroll'))
    })
    await page.waitForFunction(scroll => {
      const view = document.querySelector(scroll)
      return view?.scrollTop > 350 &&
        view.scrollHeight - view.clientHeight - view.scrollTop < 2 && !view.closest('.thread').querySelector('.jump-button')
    }, scroll)
    await run(page, async addMessage => {
      const release = Promise.withResolvers(), arrived = Promise.withResolvers()
      nextPoll = { arrived: arrived.resolve, release: release.promise }
      try {
        await page.waitForRequest(request => {
          const url = new URL(request.url())
          return url.pathname === '/mobile/api/chat' && url.searchParams.get('session') === alpha.id && url.searchParams.has('watch')
        })
        await arrived.promise
      } catch (error) {
        release.resolve()
        throw error
      }
      return () => { update = true; append = addMessage; release.resolve() }
    })
    assert.deepEqual(errors, [], 'No uncaught browser exceptions')
  } finally {
    await context.close()
  }
}

async function state(page) {
  return page.locator(scroll).evaluate(view => ({
    top: view.scrollTop, client: view.clientHeight, height: view.scrollHeight,
    gap: view.scrollHeight - view.clientHeight - view.scrollTop,
    jump: !!view.closest('.thread').querySelector('.jump-button'),
  }))
}

async function atBottom(page) {
  const current = await state(page)
  assert.ok(current.gap < 2 && !current.jump, `Expected the bottom with no jump button, got ${JSON.stringify(current)}`)
}

function frames(page) {
  // The next frame runs after the previous frame's scroll and ResizeObserver delivery.
  return page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))))
}

async function layoutScroll(page, kind) {
  const trace = await page.locator(scroll).evaluate((view, kind) => {
    const list = view.querySelector('.messages')
    const before = view.scrollTop
    let clamped = before
    view.style.overflowAnchor = 'none'
    if (kind === 'growth') {
      // Queue a native scroll event at the old bottom before the observer sees the new height.
      view.scrollTop = before - 1
      view.scrollTop = before
    } else {
      const rows = [...list.querySelectorAll('[data-msg-id]')].slice(1)
      if (kind === 'small') list.style.minHeight = `${list.offsetHeight - 24}px`
      rows.forEach(row => { row.style.display = 'none' })
      clamped = view.scrollTop
      rows.forEach(row => { row.style.display = '' })
      list.style.minHeight = ''
    }
    const extra = document.createElement('div')
    extra.style.height = '282px'
    list.append(extra)
    const gap = view.scrollHeight - view.clientHeight - view.scrollTop
    // Deliver the clamp's event after regrowth, even when Chromium coalesces the native event away.
    if (kind !== 'growth') view.dispatchEvent(new Event('scroll'))
    return { before, clamped, gap }
  }, kind)
  assert.ok(trace.gap >= 90, `Expected the regrow before event delivery: ${JSON.stringify(trace)}`)
  const drop = trace.before - trace.clamped
  assert.ok(kind === 'small' ? Math.abs(drop - 24) <= 1 : kind === 'large' ? drop > 300 : drop === 0,
    `Expected a ${kind} layout scroll: ${JSON.stringify(trace)}`)
  await frames(page)
  return trace
}

async function pollBeforeScroll(page, holdPoll, addMessage) {
  const release = await holdPoll(addMessage)
  let initial
  try {
    initial = await page.locator(scroll).evaluate((view, addMessage) => {
      window.blockChatScroll = event => { if (event.target === view) event.stopImmediatePropagation() }
      window.addEventListener('scroll', window.blockChatScroll, true)
      if (addMessage) view.dispatchEvent(new WheelEvent('wheel', { bubbles: true, deltaY: -300 }))
      view.scrollTop -= 350
      return { top: view.scrollTop, height: view.scrollHeight, client: view.clientHeight }
    }, addMessage)
  } finally {
    release()
  }
  await page.getByText('Fixture poll rendered', { exact: true }).waitFor()
  if (addMessage) await page.locator(`${scroll} [data-msg-id="${newMessage.id}"]`).waitFor()
  await frames(page)
  const beforeScroll = await state(page)
  await page.locator(scroll).evaluate(view => {
    window.removeEventListener('scroll', window.blockChatScroll, true)
    view.dispatchEvent(new Event('scroll'))
  })
  await frames(page)
  const afterScroll = await state(page)
  assert.ok(addMessage ? beforeScroll.height > initial.height : beforeScroll.height === initial.height && beforeScroll.client === initial.client,
    `Unexpected poll geometry: ${JSON.stringify({ initial, beforeScroll })}`)
  assert.ok(Math.abs(beforeScroll.top - initial.top) <= 1 && Math.abs(afterScroll.top - initial.top) <= 1 && afterScroll.jump,
    `Expected to keep the reading position through the poll: ${JSON.stringify({ initial, beforeScroll, afterScroll })}`)
}

const cases = [
  ...['small', 'large', 'growth'].map(kind => [`layout scroll: ${kind}`, async page => {
    await layoutScroll(page, kind)
    await atBottom(page)
  }]),
  ['poll before scroll: same messages', (page, holdPoll) => pollBeforeScroll(page, holdPoll, false)],
  ['poll before scroll: new message and wheel', (page, holdPoll) => pollBeforeScroll(page, holdPoll, true)],
  ['new message follows the bottom', async (page, holdPoll) => {
    const release = await holdPoll(true)
    release()
    await page.locator(`${scroll} [data-msg-id="${newMessage.id}"]`).waitFor()
    await frames(page)
    await atBottom(page)
  }],
  ['plain scrollTop write leaves the bottom and jump returns', async page => {
    await page.locator(scroll).evaluate(view => { view.scrollTop = 0 })
    const button = page.locator(chat(alpha.id)).getByRole('button', { name: jump, exact: true })
    await button.waitFor()
    assert.equal((await state(page)).top, 0)
    await button.focus()
    await page.keyboard.press('Enter')
    await button.waitFor({ state: 'detached' })
    await atBottom(page)
  }],
  ['small scrolls add up to leave the bottom; a small scroll still follows new content', async (page, holdPoll) => {
    // Each step is one wheel input and one scroll event on the same layout, as a slow touch or wheel scroll.
    const step = (page, by) => page.locator(scroll).evaluate((view, by) => {
      view.dispatchEvent(new WheelEvent('wheel', { bubbles: true, deltaY: -by }))
      view.scrollTop -= by
      view.dispatchEvent(new Event('scroll'))
      return view.scrollTop
    }, by)
    const start = (await state(page)).top
    assert.equal(await step(page, 40), start - 40)
    await frames(page)
    let now = await state(page)
    assert.ok(Math.abs(now.top - (start - 40)) <= 1 && !now.jump, `A 40px scroll stays put without Jump: ${JSON.stringify(now)}`)
    const release = await holdPoll(true)
    release()
    await page.locator(`${scroll} [data-msg-id="${newMessage.id}"]`).waitFor()
    await frames(page)
    await atBottom(page)
    const bottom = (await state(page)).top
    await step(page, 40)
    await step(page, 60)
    await frames(page)
    now = await state(page)
    assert.ok(Math.abs(now.top - (bottom - 100)) <= 1 && now.jump, `Two small scrolls leave the bottom: ${JSON.stringify(now)}`)
  }],
  ['a real wheel scroll keeps its place when a poll adds a message', async (page, holdPoll) => {
    const box = await page.locator(scroll).boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    const release = await holdPoll(true)
    await page.mouse.wheel(0, -400)
    await page.waitForFunction(selector => {
      const view = document.querySelector(selector)
      return view.scrollHeight - view.clientHeight - view.scrollTop >= 300
    }, scroll)
    const reading = (await state(page)).top
    release()
    await page.locator(`${scroll} [data-msg-id="${newMessage.id}"]`).waitFor()
    await frames(page)
    const now = await state(page)
    assert.ok(Math.abs(now.top - reading) <= 1 && now.jump, `Expected the wheel position to stay: ${JSON.stringify({ reading, now })}`)
  }],
  ['back from the terminal view opens at the bottom', async page => {
    const panel = page.locator(chat(alpha.id))
    await panel.getByRole('button', { name: 'Open terminal', exact: true }).first().click()
    await page.locator(scroll).waitFor({ state: 'detached' })
    await panel.getByRole('button', { name: 'Back to chat', exact: true }).first().click()
    await page.locator(`${scroll} [data-msg-id="${messages.at(-1).id}"]`).waitFor()
    await frames(page)
    await atBottom(page)
  }],
  ['a scroll after a re-stick short of the bottom still leaves it', async (page, holdPoll) => {
    const to = (page, gap) => page.locator(scroll).evaluate((view, gap) => {
      view.dispatchEvent(new WheelEvent('wheel', { bubbles: true, deltaY: -1 }))
      view.scrollTop = view.scrollHeight - view.clientHeight - gap
      view.dispatchEvent(new Event('scroll'))
    }, gap)
    for (const gap of [400, 80, 0, 120]) { await to(page, gap); await frames(page) }
    const reading = await state(page)
    assert.ok(reading.jump && Math.abs(reading.gap - 120) <= 1, `A 120px scroll leaves the bottom: ${JSON.stringify(reading)}`)
    const release = await holdPoll(true)
    release()
    await page.locator(`${scroll} [data-msg-id="${newMessage.id}"]`).waitFor()
    await frames(page)
    const now = await state(page)
    assert.ok(Math.abs(now.top - reading.top) <= 1 && now.jump, `The poll keeps the reading position: ${JSON.stringify({ reading, now })}`)
  }],
  ['tab switch after a clamp restores the bottom', async (page, holdPoll) => {
    const release = await holdPoll(true)
    await layoutScroll(page, 'small')
    release()
    await page.locator(`${scroll} [data-msg-id="${newMessage.id}"]`).waitFor()
    const tab = id => page.locator(`[role="tab"][data-select-pane="${id}"]:visible`).first()
    await tab(beta.id).click()
    await page.locator(`${chat(beta.id)} .chat-page [data-msg-id="${messages[0].id}"]`).waitFor()
    await page.locator(scroll).waitFor({ state: 'detached' })
    await tab(alpha.id).click()
    await page.locator(`${scroll} [data-msg-id="${newMessage.id}"]`).waitFor()
    await frames(page)
    await atBottom(page)
  }],
]

async function main() {
  const browser = await getBrowser({ local: process.env.TETHER_CDP_URL === '' })
  let passed = 0
  try {
    for (const [width, height] of [[320, 640], [1280, 800]]) {
      for (const [name, run] of cases) {
        try {
          await fixture(browser, width, height, run)
          console.log(`PASS ${width}: ${name}`)
          passed++
        } catch (error) {
          console.error(`FAIL ${width}: ${name}\n${error.stack}`)
        }
      }
    }
  } finally {
    await browser.close()
  }
  const total = cases.length * 2
  console.log(`${passed}/${total} cases passed`)
  if (passed !== total) process.exitCode = 1
}

main().catch(error => { console.error(error); process.exitCode = 1 })
