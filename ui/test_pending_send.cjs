// Run against an existing build. Every request stays in the browser fixture.
const assert = require('node:assert/strict')
const { createHash } = require('node:crypto')
const http = require('node:http')
const path = require('node:path')
const { getBrowser, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const thread = 'codex-fixture'
const image = '/fixture/.cache/mobile-tmux/uploads/8a1502c4-image.png'
const prompt = 'What is the progress? I do not see any work on it here.'
const draft = `${image} ${prompt}`
const pane = { id: '%45', tmux_session: '$1', label: 'Queue fixture', pane_name: 'Queue fixture',
  agent: 'codex', dir: '/fixture', state: 'Idle', writable: true, thread, approval: null }
const otherPane = { ...pane, id: '%46', thread: 'other-pane' }
const record = (id, text, role = 'user') => ({ id, role, text, time: new Date().toISOString() })
const copied = (id, text, images = 1) => ({ ...record(id, text), images, image_key: id })

async function main() {
  const server = http.createServer((req, res) => { res.writeHead(404); res.end() })
  const browser = await getBrowser()
  let page
  try {
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://127.0.0.1:${server.address().port}`
    page = await browser.contexts()[0].newPage()
    await page.setViewportSize({ width: 1280, height: 900 })
    page.setDefaultTimeout(8000)
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    const sends = [], chatReads = []
    let messages = [record('image', image), record('reply', 'Here is what the screenshot shows.', 'assistant')]
    let retryMessages
    let currentThread = thread
    let currentAgent = 'codex'
    let agyEvidence
    let loseAgyResponse = false
    let chatExtra = {}, receipt = null
    const receiptReads = []
    const stored = { '%45': [{ id: 1, text: draft, key: draft.slice(0, 80), seen: 0, thread }],
      '%46': [{ id: 2, text: draft, key: draft.slice(0, 80), seen: 0, thread: otherPane.thread }] }
    await page.addInitScript(initial => {
      navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
      if (sessionStorage.getItem('queue-fixture')) return
      sessionStorage.setItem('queue-fixture', 'yes')
      Object.values(initial).flat().forEach(item => { item.at = Date.now() })
      localStorage.setItem('tether.pending', JSON.stringify(initial))
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%45', voiceOff: true, voiceSound: false }))
    }, stored)
    await page.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore()
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404 })
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
        if (endpoint === 'chat') chatReads.push(url.search)
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        if (endpoint === 'command/receipt') {
          receiptReads.push(url.searchParams.get('op'))
          if (receipt === 'lost') return route.abort('failed')
          return route.fulfill({ json: receipt ? { found: true, receipt: { op_id: 'fixture', at: 1, result: receipt } } : { found: false, receipt: null } })
        }
        if (endpoint === 'message') {
          const { op_id: op, ...sent } = request.postDataJSON()
          assert.match(op, /^[A-Za-z0-9_-]{8,64}$/, 'Each send has an id')
          sends.push(sent)
          if (currentAgent === 'antigravity') {
            if (loseAgyResponse === 504) return route.fulfill({ status: 504, body: '' })
            if (loseAgyResponse) return route.abort('failed')
            return route.fulfill({ status: 503, json: { delivery: 'unknown', evidence: agyEvidence,
              error: 'Delivery unknown. Check the Antigravity terminal before sending again.' } })
          }
          // A broken transcript stays broken: the server answers the send but the chat still has no list.
          if (Array.isArray(messages)) messages = [...messages, record('retry', sent.message)]
          return route.fulfill({ json: { ok: true } })
        }
        const responses = {
          'autonomy/review': emptyApiFixtures['autonomy/review'],
          reminders: emptyApiFixtures.reminders,
          sessions: { sessions: [{ ...pane, agent: currentAgent, thread: currentThread }, otherPane], default_thread: currentThread },
          chat: { messages: retryMessages && !url.searchParams.has('preview') ? retryMessages : messages,
            busy: false, thread: currentThread, agent: currentAgent, writable: true,
            session: pane.id, earlier: 0, limit: 100, state: pane.state, approval: null, ...chatExtra },
          'work/board': { revision: 1, projects: [], items: [], stages: [] },
          'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
          undo: { entries: [], next_undo: null, next_redo: null, next_undo_label: null, next_redo_label: null },
          update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test fixture', office: false },
          catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: pane.id, running: 0, runs: [] },
          subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
          'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
          'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
        }
        return route.fulfill({ json: responses[endpoint] ?? {} })
      }
      if (url.pathname === '/blank') return route.fulfill({ contentType: 'text/html', body: '' })
      if (!url.pathname.startsWith('/chat/')) return route.fulfill({ status: 404 })
      const file = url.pathname === '/chat/' ? path.join(dist, 'index.html') : path.resolve(dist, '.' + url.pathname.slice('/chat'.length))
      assert.ok(file.startsWith(dist + path.sep))
      return route.fulfill({ path: file })
    })

    const open = async () => {
      await page.goto(`${origin}/chat/?session=%2545`, { waitUntil: 'load' })
      await page.locator('.composer textarea:enabled').waitFor().catch(async error => {
        throw new Error(`Composer did not load. ${errors.join(' ')} ${(await page.locator('body').textContent()).slice(0, 400)}`, { cause: error })
      })
    }
    // Leave the app first. A running page keeps its queue in memory and saves it again over this change (B1606).
    const replacePending = async items => {
      await page.goto(`${origin}/blank`)
      await page.evaluate(items => localStorage.setItem('tether.pending', JSON.stringify(items)), items)
    }
    const readPending = async () => page.evaluate(() => JSON.parse(localStorage.getItem('tether.pending') || '{}'))

    await open()
    const failure = page.getByRole('button', { name: '1 not sent', exact: true })
    await failure.waitFor({ timeout: 3000 }).catch(async error => {
      const queued = page.getByRole('button', { name: '1 queued', exact: true })
      if (await queued.isVisible()) {
        await queued.click()
        assert.doesNotMatch(await page.locator('.pending-message').textContent(), /Sending…/, 'The partial send must leave Sending and preserve the unsent text for recovery')
      }
      throw error
    })
    await failure.click()
    const card = page.locator('.failed-message')
    assert.match(await card.textContent(), /Image delivered, but the message text was not sent/)
    assert.match(await card.textContent(), new RegExp(prompt.replace(/[?.]/g, '\\$&')))
    assert.equal((await readPending())['%45'][0].text, prompt)
    assert.equal((await readPending())['%46'][0].text, draft)
    await open()
    await failure.click()
    await card.getByRole('button', { name: 'Retry' }).click()
    await failure.waitFor({ state: 'detached' })
    await page.waitForFunction(() => !JSON.parse(localStorage.getItem('tether.pending') || '{}')['%45'])
    assert.deepEqual(sends, [{ session: '%45', thread, message: prompt }])

    const queued = { ...stored['%45'][0], at: Date.now() }
    const cases = [
      { name: 'complete text with attachment', messages: [record('both', `${image}\n${prompt}`)], clears: true },
      { name: 'unrelated image never clears a send', messages: [record('other', `${image.replace('8a1502c4', '12345678')}\n${prompt}`)] },
      { name: 'the same path under another thread cannot clear it', messages: [record('other-thread', `${image}\n${prompt}`)], thread: 'other-thread' },
      { name: 'no new transcript record', messages: [record('old', `${image}\n${prompt}`)], seen: 1 },
      { name: 'expired partial delivery preserves the unsent text', messages: [record('aged-image', image)], expired: true, recovers: true },
      { name: 'expired pending send without evidence expires', messages: [], expired: true, clears: true },
      // Codex 0.177.3 records its own copy of the picture, so the record has labels and a count but no upload path (B1631).
      { name: 'copied picture with the whole text', messages: [copied('copied', `[Image #1]  ${prompt}`)], clears: true },
      { name: 'copied picture without the text', messages: [copied('copied-image', '[Image #1]')], recovers: true },
      { name: 'another number of copied pictures', messages: [copied('copied-two', `[Image #1] [Image #2] ${prompt}`, 2)] },
      { name: 'a send of only a picture', text: image, messages: [copied('copied-only', '[Image #1]')], clears: true },
      { name: 'a send of only a picture with an older copy', text: image, messages: [copied('copied-old', '[Image #1]')], seen: 1 },
      { name: 'expired non-Codex pending send expires', messages: [record('claude-image', image)], agent: 'claude', expired: true, clears: true },
    ]
    for (const scenario of cases) {
      messages = scenario.messages
      currentThread = scenario.thread ?? thread
      currentAgent = scenario.agent ?? 'codex'
      const at = Date.now() - (scenario.expired ? 31 * 60 * 1000 : 0)
      const text = scenario.text ?? draft
      await replacePending({ '%45': [{ ...queued, text, key: text.slice(0, 80), at, seen: scenario.seen ?? 0 }] })
      await open()
      if (scenario.clears) await page.waitForFunction(() => !JSON.parse(localStorage.getItem('tether.pending') || '{}')['%45'])
      else if (scenario.recovers) {
        await failure.waitFor({ timeout: 3000 })
        assert.equal((await readPending())['%45'][0].text, prompt, scenario.name)
      } else await page.getByRole('button', { name: '1 queued', exact: true }).waitFor({ timeout: 3000 })
      assert.equal(!!(await readPending())['%45'], !scenario.clears, scenario.name)
    }

    messages = []
    currentAgent = 'codex'
    await replacePending({ '%45': [{ ...queued, failed: 'Offline', offline: true }] })
    await open()
    await failure.click()
    retryMessages = [record('lost-ack', `${image}\n${prompt}`)]
    await card.getByRole('button', { name: 'Retry' }).click()
    await failure.waitFor({ state: 'detached' })
    assert.equal(sends.length, 1, 'When the first response was lost, retry must check for delivery before posting again')
    // Chat data is not trusted. A Codex image send must still go out when the transcript is not a list, or has bad entries.
    for (const [name, broken, clears] of [['an object', {}, false], ['bad entries', [null, { role: 'user', text: 5 }], true]]) {
      const before = sends.length
      messages = broken
      retryMessages = undefined
      await replacePending({})
      await open()
      await page.locator('.composer textarea').fill(draft)
      await page.getByRole('button', { name: 'Send message', exact: true }).click()
      await page.waitForFunction(() => document.querySelector('.composer textarea')?.value === '')
      assert.equal(sends.length, before + 1, `${name}: the send must POST`)
      assert.deepEqual(sends.at(-1), { session: '%45', thread, message: draft }, name)
      if (clears) {
        // The bad entries drop out; the new record lands in a valid list, so the send leaves the queue.
        await page.waitForFunction(() => !JSON.parse(localStorage.getItem('tether.pending') || '{}')['%45'])
      } else {
        // No list to check against: the send stays queued, not failed.
        await page.getByRole('button', { name: '1 queued', exact: true }).waitFor()
        const [item] = (await readPending())['%45']
        assert.equal(item.text, draft, name)
        assert.equal(item.failed, undefined, name)
      }
      assert.equal(await page.getByText('Tether stopped').count(), 0, name)
    }
    console.log('A Codex image send posts and keeps the right queue when the transcript is an object or has bad entries')
    console.log('Pending Codex sends preserve unsent text, retry only missing content, and reconcile within the original pane and thread')

    // A refused paste may already be in Codex. Review it without posting the message twice.
    messages = []
    await replacePending({})
    await open()
    let refused = 0
    await page.route('**/terminal/live/**', route => route.fulfill({ contentType: 'text/html', body: 'Terminal fixture' }))
    const refuse = route => {
      refused++
      return route.fulfill({ status: 503, json: { code: 'draft-unverified', error: 'Review the draft.' } })
    }
    await page.route('**/mobile/api/message', refuse)
    await page.locator('.composer textarea').fill(draft)
    await page.getByRole('button', { name: 'Send message', exact: true }).click()
    await failure.click()
    assert.equal(await card.getByRole('button', { name: 'Retry' }).count(), 0)
    await card.getByRole('button', { name: 'Review in terminal' }).click()
    await page.locator('iframe.live-terminal').waitFor()
    assert.equal(refused, 1)
    await page.unroute('**/mobile/api/message', refuse)
    await page.getByRole('button', { name: 'Back to chat', exact: true }).first().click()
    await page.locator('.composer textarea:enabled').waitFor()

    // B1625: the reply is lost. The bubble checks the chat, and only a finished check says "Not sent".
    const prompted = 'Run the nightly report'
    const checking = page.getByRole('button', { name: /Checking delivery…/ })
    const pendingGone = () => page.waitForFunction(() => !JSON.parse(localStorage.getItem('tether.pending') || '{}')['%45'])
    let onLost, lostSends = 0
    const loseReply = async route => { lostSends++; await onLost?.(); return route.abort('failed') }
    const sendLost = async (text = prompted) => {
      await page.locator('.composer textarea').fill(text)
      await page.getByRole('button', { name: /^(Send message|Run command)$/ }).click()
      await checking.waitFor()
      assert.equal(await failure.count(), 0, 'No "Not sent" before the check finishes')
    }
    // Skip the wait: the server cannot write the message any more.
    const endCheck = async () => {
      const saved = await readPending()
      saved['%45'].forEach(item => { item.checkUntil = Date.now() })
      await replacePending(saved)
      await open()
    }
    const start = async (list = []) => { messages = list; chatExtra = {}; receipt = null; onLost = undefined; await replacePending({}); await open() }
    currentAgent = 'claude'
    currentThread = thread
    retryMessages = undefined
    await page.route('**/mobile/api/message', loseReply)

    // It arrived: the bubble leaves when the chat has it.
    await start([{ ...record('before', prompted), time: new Date(Date.now() - 60000).toISOString() }])
    await sendLost()
    await checking.click()
    assert.match(await page.locator('.pending-message').textContent(), /Checking delivery…/)
    assert.equal(await page.locator('.pending-message button').count(), 0, 'No Retry while the check runs')
    messages = [...messages, record('landed', prompted)]
    await pendingGone()

    // It waits in the agent's queue: that is an arrival too.
    await start()
    await sendLost()
    chatExtra = { state: 'Working', queued: [{ id: 1, text: prompted, time: new Date().toISOString() }] }
    await pendingGone()
    await page.getByRole('button', { name: '1 queued', exact: true }).waitFor()

    // It did not arrive. An older equal message does not count. A chat that cannot be read does not end the check.
    await start([{ ...record('before', prompted), time: new Date(Date.now() - 60000).toISOString() }])
    await sendLost()
    chatExtra = { messages: null }
    await endCheck()
    await page.waitForTimeout(1500)
    assert.equal(await checking.count(), 1)
    assert.equal(await failure.count(), 0, 'An unreadable chat must not say "Not sent"')
    chatExtra = {}
    await failure.waitFor()
    await failure.click()
    assert.match(await card.textContent(), /Not sent/)
    assert.equal(await card.getByRole('button', { name: 'Retry', exact: true }).count(), 1)
    const before = lostSends
    await page.waitForTimeout(3500)
    assert.equal(lostSends, before, 'Tether never sends the message again by itself')
    // It lands after all: "Not sent" goes away.
    messages = [...messages, record('late', prompted)]
    await pendingGone()

    // Two equal prompts, one arrival: one stays.
    await start()
    await sendLost()
    await page.locator('.composer textarea').fill(prompted)
    await page.getByRole('button', { name: 'Send message', exact: true }).click()
    await page.getByRole('button', { name: 'Checking 2 deliveries…', exact: true }).waitFor()
    messages = [record('one', prompted)]
    await page.waitForFunction(() => JSON.parse(localStorage.getItem('tether.pending') || '{}')['%45']?.length === 1)
    await endCheck()
    await failure.waitFor()

    // Two equal prompts leave Claude's queue together, before a read shows both. The first one has an older queue time.
    const queuedAt = new Date(Date.now() - 20000).toISOString()
    await start()
    chatExtra = { state: 'Working', queued: [{ id: 1, text: prompted, time: queuedAt }] }
    await open()
    await page.getByRole('button', { name: '1 queued', exact: true }).waitFor()
    await sendLost()
    chatExtra = {}
    messages = [{ ...record('first', prompted), time: queuedAt }, record('second', prompted)]
    await pendingGone()

    // Only the older copy arrives: the lost one is still missing.
    await start()
    chatExtra = { state: 'Working', queued: [{ id: 1, text: prompted, time: queuedAt }] }
    await open()
    await page.getByRole('button', { name: '1 queued', exact: true }).waitFor()
    await sendLost()
    chatExtra = {}
    messages = [{ ...record('first', prompted), time: queuedAt }]
    await endCheck()
    await failure.waitFor()

    // Other text that holds a short prompt is not an arrival. The folder note that Tether adds does not hide one.
    await start()
    await sendLost('ok')
    messages = [record('other', 'look at the logs')]
    await endCheck()
    await failure.waitFor()
    messages = [...messages, record('noted', '[Working directory changed to /srv/app. Run commands and resolve relative paths there.] ok')]
    await pendingGone()
    await start()
    await sendLost('!ls')
    messages = [record('shell', '! ls')]
    await pendingGone()
    const long = `Check the release notes ${'and the change list '.repeat(6)}`.trim()
    await start()
    await sendLost(long)
    messages = [record('long', `${long} [Image #1]`)]
    await pendingGone()

    // B1627: Claude queues a shell command without its "!". The command waits there past the check: it arrived.
    await start()
    await sendLost('!git status')
    chatExtra = { state: 'Working', queued: [{ id: 1, text: 'git status', time: new Date().toISOString() }] }
    await endCheck()
    await pendingGone()
    assert.equal(await failure.count(), 0, 'A queued shell command must not say "Not sent"')

    // An equal text that another waiting send put in the queue is not the lost one, in both directions.
    for (const [waits, lost] of [['git status', '!git status'], ['!git status', 'git status']]) {
      await start()
      await replacePending({ '%45': [{ id: 1, text: waits, key: waits, seen: 0, thread, at: Date.now() }] })
      chatExtra = { state: 'Working', queued: [{ id: 1, text: 'git status', time: new Date().toISOString() }] }
      await open()
      await page.getByRole('button', { name: '1 queued', exact: true }).waitFor()
      await sendLost(lost)
      await endCheck()
      await page.getByRole('button', { name: '1 queued · 1 not sent', exact: true }).waitFor().catch(error => { throw new Error(`${waits} waits, ${lost} is lost`, { cause: error }) })
    }

    // A send that left the queue takes no entry there, also when the page's list is older than the read (B1627).
    const queuedNow = text => ({ id: 1, text, time: new Date().toISOString() })
    for (const [name, saved, lost, extra, landed] of [
      ['the waiting prompt entered the chat', 'git status', '!git status', {}, [record('left', 'git status')]],
      ['the waiting command runs', '!git status', 'git status', { bang: { command: 'git status', output: '' } }, []],
      ['the waiting prompt is from another thread', 'git status', '!git status', {}, [], '00000000-0000-4000-8000-000000000099'],
    ].map(([name, saved, lost, extra, landed, other = thread]) => [name, { id: 1, text: saved, key: saved, seen: 0, thread: other, at: Date.now() }, lost, extra, landed])) {
      const failed = { id: 2, text: lost, key: lost, seen: 0, thread, at: Date.now(), sentAt: Date.now() - 2000, checkUntil: Date.now() }
      await start()
      messages = landed
      chatExtra = { state: 'Working', queued: [queuedNow('git status')], ...extra }
      await replacePending({ '%45': [saved, failed] })
      await open()
      await page.waitForFunction(text => !(JSON.parse(localStorage.getItem('tether.pending') || '{}')['%45'] ?? []).some(item => item.text === text), lost)
        .catch(error => { throw new Error(name, { cause: error }) })
      assert.equal(await failure.count(), 0, name)
    }

    // Retry reads the chat again. The page still lists a prompt that this read shows in the chat: the queue entry is the lost command.
    await start()
    chatExtra = { state: 'Working', queued: [] }
    await replacePending({ '%45': [{ id: 1, text: 'git status', key: 'git status', seen: 0, thread, at: Date.now() },
      { id: 2, text: '!git status', key: '!git status', seen: 0, thread, at: Date.now(), sentAt: Date.now() - 2000, failed: 'Fixture lost' }] })
    await open()
    await page.getByRole('button', { name: '1 queued · 1 not sent', exact: true }).click()
    const sendsBefore = lostSends
    const freshRead = async route => route.request().url().includes('sends=1')
      ? (messages = [record('left', 'git status')], chatExtra = { state: 'Working', queued: [queuedNow('git status')] }, route.fallback()) : route.fallback()
    await page.route('**/mobile/api/chat?*', freshRead)
    await page.locator('.failed-message').getByRole('button', { name: 'Retry', exact: true }).click()
    await pendingGone()
    await page.unroute('**/mobile/api/chat?*', freshRead)
    assert.equal(lostSends, sendsBefore, 'Retry must not send a command that waits in the queue')

    // A Retry after a server error counts equal prompts again when it loses its reply: the copy that came in between
    // is not the retried one.
    await start()
    const serverError = route => route.fulfill({ status: 500, json: { error: 'Fixture error' } })
    await page.route('**/mobile/api/message', serverError)
    await page.locator('.composer textarea').fill(prompted)
    await page.getByRole('button', { name: 'Send message', exact: true }).click()
    await failure.waitFor()
    assert.equal((await readPending())['%45'][0].sentAt, undefined)
    await page.unroute('**/mobile/api/message', serverError)
    chatExtra = { state: 'Working', queued: [{ id: 1, text: prompted, time: new Date().toISOString() }] }
    await failure.click().catch(() => {})
    await page.locator('.failed-message').getByRole('button', { name: 'Retry', exact: true }).click()
    await checking.waitFor()
    assert.equal((await readPending())['%45'][0].seen, 1, 'The queued copy from another sender is not this Retry')
    await endCheck()
    await page.getByRole('button', { name: '1 queued · 1 not sent', exact: true }).waitFor()
    chatExtra.queued.push({ id: 2, text: prompted, time: new Date().toISOString() })
    await pendingGone()

    // The server still holds the send: the check goes on. It says so only to a read that asks.
    await start()
    await sendLost()
    chatExtra = { sending: true }
    await endCheck()
    await page.waitForTimeout(1500)
    assert.equal(await checking.count(), 1)
    assert.equal(await failure.count(), 0, 'No "Not sent" while the server still holds the send')
    assert.ok(chatReads.some(url => url.includes('sends=1')))
    chatExtra = {}
    await failure.waitFor()

    // Codex hides its queue behind an approval, so the check goes on until the queue can be read.
    currentAgent = 'codex'
    for (const state of ['Approval', 'Input needed']) {
      await start()
      await sendLost()
      chatExtra = { state, queued: null }
      await endCheck()
      await page.waitForTimeout(1500)
      assert.equal(await checking.count(), 1, state)
      assert.equal(await failure.count(), 0, `Codex ${state} hides the queue`)
    }
    chatExtra = { state: 'Working', queued: [{ text: prompted, time: null, kind: 'queued' }] }
    await pendingGone()
    currentAgent = 'claude'

    // One check that stays open does not hold up another.
    await start()
    await sendLost('First prompt')
    await page.locator('.composer textarea').fill('Second prompt')
    await page.getByRole('button', { name: 'Send message', exact: true }).click()
    await page.getByRole('button', { name: 'Checking 2 deliveries…', exact: true }).waitFor()
    const two = await readPending()
    two['%45'][0].checkUntil = Date.now()
    two['%45'][1].checkUntil = Date.now() + 1500
    await replacePending(two)
    chatExtra = { sending: true }
    await open()
    await page.waitForTimeout(2000)
    chatExtra = {}
    await page.getByRole('button', { name: '2 not sent', exact: true }).waitFor()

    // Another chat, or a command that leaves no record, proves nothing.
    for (const [name, text, next] of [['another thread', prompted, 'next-thread'], ['a command', '/rename nightly', thread]]) {
      currentThread = thread
      await start()
      await sendLost(text)
      currentThread = next
      await endCheck()
      await page.getByRole('button', { name: '1 delivery unknown', exact: true }).waitFor().catch(error => { throw new Error(name, { cause: error }) })
    }
    // The command was found after all: "Delivery unknown" goes away.
    messages = [record('command', '/rename nightly')]
    await pendingGone()
    chatExtra = {}
    currentThread = thread

    // B1659: the chat does not show the message, but the server's receipt says what happened to the send.
    // Enter was pressed: this is never "Not sent", and the check goes on while the hooks run.
    await start()
    await sendLost()
    const [sentOp] = (await readPending())['%45'].map(item => item.op)
    assert.match(sentOp, /^[A-Za-z0-9_-]{8,64}$/)
    receipt = { error: 'Delivery is unconfirmed.', draft: false, code: 'delivery-unconfirmed' }
    chatExtra = { state: 'Working' }
    await endCheck()
    await page.waitForFunction(() => JSON.parse(localStorage.getItem('tether.pending'))['%45'][0].unconfirmed)
    assert.equal(receiptReads.at(-1), sentOp)
    assert.equal(await checking.count(), 1)
    chatExtra = {}
    await page.getByRole('button', { name: '1 delivery unknown', exact: true }).waitFor()
    assert.equal(await failure.count(), 0, 'No "Not sent" after Enter')
    messages = [record('receipt-late', prompted)]
    await pendingGone()

    // The server accepted it: an ordinary queued message.
    await start()
    await sendLost()
    receipt = { accepted: true, delivery: 'submitted' }
    await endCheck()
    await page.getByRole('button', { name: '1 queued', exact: true }).waitFor()
    assert.equal(await failure.count(), 0)
    assert.equal((await readPending())['%45'][0].op, undefined, 'An answered send does not keep its id')
    messages = [record('receipt-accepted', prompted)]
    await pendingGone()

    // The receipt cannot be read: ask again. No receipt: "Not sent", and Retry uses the id again.
    await start()
    await sendLost()
    const lostOp = (await readPending())['%45'][0].op
    receipt = 'lost'
    await endCheck()
    await page.waitForTimeout(1500)
    assert.equal(await checking.count(), 1)
    assert.equal(await failure.count(), 0, 'An unread receipt must not say "Not sent"')
    receipt = null
    await failure.click()
    await page.unroute('**/mobile/api/message', loseReply)
    const retried = page.waitForRequest(request => request.url().endsWith('/mobile/api/message'))
    await page.locator('.failed-message').getByRole('button', { name: 'Retry', exact: true }).click()
    assert.equal((await retried).postDataJSON().op_id, lostOp)
    await pendingGone()
    // An answered refusal does not keep the id: its Retry is a new send.
    const refuseOnce = route => route.fulfill({ status: 500, json: { error: 'Fixture error' } })
    await start()
    await page.route('**/mobile/api/message', refuseOnce)
    await page.locator('.composer textarea').fill(prompted)
    await page.getByRole('button', { name: 'Send message', exact: true }).click()
    await failure.waitFor()
    assert.equal((await readPending())['%45'][0].op, undefined)
    await page.unroute('**/mobile/api/message', refuseOnce)
    console.log('A lost reply shows "Checking delivery…", and "Not sent" only after a finished check')

    // B1619: Tether pressed Enter, but Claude's prompt hooks held the record back longer than the server waits.
    let unconfirmedSends = 0
    const unconfirmed = async route => {
      unconfirmedSends++
      return route.fulfill({ status: 503, json: { code: 'delivery-unconfirmed', draft: false, error: 'Delivery is unconfirmed.' } })
    }
    const checkedUnknown = page.getByRole('button', { name: '1 delivery unknown', exact: true })
    await page.route('**/mobile/api/message', unconfirmed)
    // The hooks end and the record arrives.
    await start([{ ...record('before', long), time: new Date(Date.now() - 60000).toISOString() }])
    await sendLost(long)
    assert.equal(await page.getByText('Delivery is unconfirmed.').count(), 0, 'A message that can still arrive shows no error')
    messages = [...messages, record('hooked', long)]
    await pendingGone()
    // The hooks run past the check time: the check goes on while Claude works.
    await start()
    await sendLost(long)
    chatExtra = { state: 'Working' }
    await endCheck()
    await page.waitForTimeout(1500)
    assert.equal(await checking.count(), 1)
    messages = [record('hooked-late', long)]
    await pendingGone()
    // A hook blocked it: Claude stops with no record. Enter was pressed, so this is not "Not sent" and has no Retry.
    await start()
    await sendLost(long)
    await endCheck()
    await checkedUnknown.click()
    assert.match(await card.textContent(), /Delivery unknown\. Check the terminal\./)
    assert.doesNotMatch(await card.textContent(), /Not sent/)
    assert.equal(await card.getByRole('button', { name: 'Retry', exact: true }).count(), 0)
    assert.equal(unconfirmedSends, 3, 'Tether never sends the message again by itself')
    messages = [record('hooked-later', long)]
    await pendingGone()
    // A long turn does not keep the check open for ever.
    await start()
    await sendLost(long)
    chatExtra = { state: 'Working' }
    const stuck = await readPending()
    stuck['%45'][0].checkUntil = Date.now() - 50000
    await replacePending(stuck)
    await open()
    await checkedUnknown.waitFor()
    // Another conversation in the pane works: its state says nothing about this message.
    await start()
    await sendLost(long)
    currentThread = 'next-thread'
    chatExtra = { state: 'Working' }
    await endCheck()
    await checkedUnknown.waitFor()
    currentThread = thread
    // Any other server refusal still says "Not sent" with Retry.
    await page.unroute('**/mobile/api/message', unconfirmed)
    const refusedSend = route => route.fulfill({ status: 503, json: { draft: false, error: 'Tether could not read the tab.' } })
    await page.route('**/mobile/api/message', refusedSend)
    await start()
    await page.locator('.composer textarea').fill(long)
    await page.getByRole('button', { name: 'Send message', exact: true }).click()
    await failure.click()
    assert.match(await card.textContent(), /Not sent: Tether could not read the tab\./)
    assert.equal(await card.getByRole('button', { name: 'Retry', exact: true }).count(), 1)
    await page.unroute('**/mobile/api/message', refusedSend)
    chatExtra = {}
    console.log('An unconfirmed Enter is checked while the hooks run, and never ends as "Not sent"')

    const agy = 'agy-fixture'
    const agyPrompt = 'Check the release logs. Report only errors.'
    const agyKey = createHash('sha256').update(agyPrompt).digest('hex')
    const since = Math.floor(Date.now() / 1000)
    agyEvidence = { after: 4, since, key: agyKey }
    const oldTime = new Date((since - 60) * 1000).toISOString()
    const agyRecord = (id, time = new Date(since * 1000).toISOString()) => ({ ...record(id, agyPrompt), time, agy_input: agyKey })
    const unknown = count => page.getByRole('button', { name: `${count} ${count === 1 ? 'delivery' : 'deliveries'} unknown`, exact: true })
    const postAgy = async () => {
      await page.locator('.composer textarea').fill(agyPrompt)
      await page.getByRole('button', { name: 'Send message', exact: true }).click()
      await unknown(1).waitFor()
      await page.waitForFunction(() => document.querySelector('.composer textarea')?.value === '')
    }
    currentAgent = 'antigravity'
    currentThread = agy
    retryMessages = undefined
    messages = [agyRecord('4', oldTime)]
    await replacePending({})
    await open()
    const beforeAgy = sends.length
    await postAgy()
    const [saved] = (await readPending())[pane.id]
    assert.equal(saved.text, agyPrompt)
    assert.deepEqual(saved.deliveryUnknown, agyEvidence)

    for (const scenario of [
      { name: 'an old step', row: agyRecord('4') },
      { name: 'an old time', row: agyRecord('5', oldTime) },
      { name: 'another thread', row: agyRecord('5'), thread: 'other-agy-thread' },
      { name: 'one receipt for identical sends', row: agyRecord('5'), count: 2 },
      { name: 'a fresh exact receipt', row: agyRecord('5'), count: 0 },
    ]) {
      currentThread = scenario.thread ?? agy
      const count = scenario.count ?? 1
      const old = { ...saved, at: Date.now() - 31 * 60 * 1000 }
      await replacePending({ [pane.id]: count === 2 ? [old, { ...old, id: old.id + 1 }] : [old] })
      const marker = record(`state-${scenario.name}`, scenario.name, 'assistant')
      messages = [scenario.row, marker]
      await open()
      await page.locator('.chat-page .chat-scroll').getByText(scenario.name, { exact: true }).waitFor()
      if (count) await unknown(count).waitFor()
      else await page.waitForFunction(id => !JSON.parse(localStorage.getItem('tether.pending') || '{}')[id], pane.id)
      assert.equal((await readPending())[pane.id]?.length ?? 0, count, scenario.name)
    }
    assert.equal(sends.length, beforeAgy + 1, 'Reconciliation must never make another POST')

    // B1625: a lost response is checked too. The chat does not show Antigravity's queue, so the check never says "Not sent".
    const postLostAgy = async () => {
      messages = [agyRecord('4', oldTime)]
      await replacePending({})
      await open()
      await page.locator('.composer textarea').fill(agyPrompt)
      await page.getByRole('button', { name: 'Send message', exact: true }).click()
      await checking.waitFor()
      assert.equal(await unknown(1).count(), 0)
    }
    loseAgyResponse = 'abort'
    await postLostAgy()
    messages = [...messages, record('5', agyPrompt)]
    await pendingGone()
    loseAgyResponse = 504
    await postLostAgy()
    await endCheck()
    await unknown(1).waitFor()
    assert.equal(await failure.count(), 0, 'Antigravity never ends as "Not sent" after a lost reply')
    const [lost] = (await readPending())[pane.id]
    assert.equal(lost.text, agyPrompt)
    assert.equal(lost.deliveryUnknown, null)
    assert.equal(await page.locator('.composer textarea').inputValue(), '')
    await unknown(1).click()
    await card.getByRole('alert').waitFor()
    assert.match(await card.textContent(), /Delivery unknown\. Check the terminal\./)
    assert.equal(await card.getByRole('button', { name: 'Retry', exact: true }).count(), 0)
    await card.getByRole('button', { name: 'Edit', exact: true }).click()
    assert.equal(await page.locator('.composer textarea').inputValue(), agyPrompt)
    assert.equal(sends.length, beforeAgy + 3)
    console.log('Antigravity pending sends require one fresh receipt in the original thread and preserve an unconfirmed network send')
    assert.deepEqual(errors, [], 'No uncaught browser exceptions')
  } finally {
    await page?.close()
    await browser.close()
    await new Promise(resolve => server.close(resolve))
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
