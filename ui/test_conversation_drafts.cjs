// Run against ui/dist or DIST=<build>. Every terminal write and attachment stays in the browser fixture.
const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
const { getBrowser, prefsStore } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
// ASK_SHOTS=DIR saves the answer-rule states of the bridge ask form at 320 and 1280 px.
const askShots = process.env.ASK_SHOTS && path.resolve(process.env.ASK_SHOTS)
const pane = { id: '%45', tmux_session: '$1', label: 'Draft fixture', pane_name: 'Draft fixture',
  agent: 'claude', dir: '/fixture', state: 'Idle', writable: true, thread: 'first-thread', approval: null, holdEpoch: 'boot:1' }
const chatEpoch = 'boot:2'
const second = 'second-thread'
const pendingThread = 'pending-321-800'
const otherProcess = 'pending-321-801'
const api = '/mobile/api/'
const time = '2026-07-01T12:00:00Z'
const fileName = 'fixture note.txt'
const filePath = `/fixture/${fileName}`
const sharedFile = { id: 'fixture-share', name: fileName, size: 12, mime: 'text/plain', kind: 'text',
  created: time, modified: time, has_thumb: false, source: 'you' }
const sharePath = `/fixture/uploads/${fileName}`
const fixture = {
  sessions: { sessions: [pane], default_thread: pane.thread },
  host: { name: 'Fixture', office: false }, 'projects/marks': {}, 'projects/backlog': { text: '' },
  'side-shells': { shells: [] }, 'work/board': { revision: 1, projects: [], items: [], stages: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  catalog: { commands: [{ name: 'clear', description: 'Start a new conversation', kind: 'builtin' }], plugins: [], mcp: [], note: '' },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'codex-runs': { pane: pane.id, running: 0, runs: [] },
  'files/places': { pinned: [], sessions: [], disk: null },
  'share/uploads': { uploads: [] },
  'share/to-chat': { path: sharePath },
}
function snapshot(thread, extra = {}) {
  const marker = thread ?? extra.pending_thread ?? 'Fresh thread'
  return {
    thread, agent: pane.agent, session: pane.id, writable: true, approval: null, earlier: 0, limit: 40,
    busy: false, state: 'Idle', holdEpoch: chatEpoch, messages: [{ id: marker, text: marker, role: 'assistant', time }], ...extra,
  }
}
const working = { busy: true, state: 'Working' }
const queued = { ...working, queued: [{ text: 'Text waiting in the terminal', time }] }
const applying = 'Claude is applying the answer. Try again in a moment.'
const staleScreen = 'A permission request was answered after this screen was shown. Review the screen and try again.'
const threadChanged = 'The thread changed. Review the chat, then try again.'
const chatChanged = 'The chat changed. Check it, then try again.'
const requestFor = (page, endpoint) => page.waitForRequest(request =>
  request.method() === 'POST' && new URL(request.url()).pathname === api + endpoint)
async function draftIs(page, box, expected) {
  await page.waitForFunction(value => document.querySelector('.composer textarea')?.value === value, expected).catch(async error => {
    assert.equal(await box.inputValue(), expected, 'The composer must keep the expected draft')
    throw error
  })
}
const file = name => ({ name, mimeType: 'text/plain', buffer: Buffer.from('fixture file') })
let caseNumber = 0

async function withChat(context, width, { initial, initialThread = pane.thread, prefs }, test) {
  const page = await context.newPage()
  const origin = `http://drafts-${process.pid}-${++caseNumber}.test`
  const held = new Map()
  const uploads = []
  const errors = []
  const stored = prefsStore({ prefs })
  let chat = snapshot(initialThread, initial)
  try {
    page.setDefaultTimeout(6000)
    await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
    page.on('pageerror', error => errors.push(error.stack?.split('\n').slice(0, 3).join('\n') ?? error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith(api)) {
        const endpoint = url.pathname.slice(api.length)
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        if (endpoint === 'chat') return route.fulfill({ json: chat })
        if (endpoint === 'prefs') {
          return route.fulfill({ json: request.method() === 'POST' ? stored.post(request.postDataJSON()) : stored.get() })
        }
        if (endpoint === 'files/list') return route.fulfill({ json: {
          path: url.searchParams.get('path'), entries: [{ name: fileName, path: filePath, kind: 'text', dir: false, size: 12, modified: 1782907200 }],
        } })
        if (endpoint === 'share/list') return route.fulfill({ json: {
          files: url.searchParams.get('source') === 'agent' ? [] : [sharedFile], next: null, usage: { used: 12, quota: 1024, count: 1 },
        } })
        let json = fixture[endpoint] ?? {}
        if (endpoint === 'upload') {
          const headers = request.headers()
          const name = decodeURIComponent(headers['x-filename'])
          uploads.push({ name, session: headers['x-session'], thread: headers['x-thread'] })
          json = { path: `/fixture/uploads/${name}`, name }
        }
        const pending = held.get(endpoint)
        if (pending) {
          held.delete(endpoint)
          const response = await pending.promise
          if (response?.status) return route.fulfill(response)
          json = response ?? json
        }
        return route.fulfill({ json })
      }
      if (!url.pathname.startsWith('/chat/') || url.pathname === '/chat/sw.js') return route.fulfill({ status: 404 })
      const asset = url.pathname === '/chat/' ? path.join(dist, 'index.html') : path.resolve(dist, '.' + url.pathname.slice('/chat'.length))
      assert(asset.startsWith(dist + path.sep))
      return route.fulfill({ path: asset })
    })
    await page.addInitScript(({ paneId, prefs }) => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
      if (!sessionStorage.getItem('draft-fixture')) {
        sessionStorage.setItem('draft-fixture', '1')
        localStorage.setItem('tmux-chat.prefs.synced', '1')
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: paneId, voiceOff: true, voiceSound: false, ...prefs }))
      }
      window.revokedDraftFixtureUrls = []
      const revoke = URL.revokeObjectURL
      URL.revokeObjectURL = url => {
        window.revokedDraftFixtureUrls.push(url)
        revoke.call(URL, url)
      }
    }, { paneId: pane.id, prefs })
    await page.goto(`${origin}/chat/?session=${encodeURIComponent(pane.id)}`, { waitUntil: 'domcontentloaded' })
    const box = page.locator('.composer textarea')
    await page.locator('.composer textarea:enabled').waitFor()
    const advance = async (thread, extra) => {
      // Keep the /sessions pane list on the first thread. /chat learns about the native reset first.
      chat = snapshot(thread, extra)
      await page.getByText(chat.messages[0].text, { exact: true }).waitFor()
      assert.equal(await page.locator('.chat-panel').getAttribute('data-pane'), pane.id)
    }
    const active = []
    const hold = endpoint => {
      const gate = Promise.withResolvers()
      held.set(endpoint, gate)
      active.push(gate)
      return gate.resolve
    }
    try {
      await test({ page, box, advance, hold, uploads })
      assert.deepEqual(errors, [], 'The fixture must have no uncaught browser errors')
    } finally {
      for (const gate of active) gate.resolve()
    }
  } finally {
    await page.close()
  }
}

async function restore(page, text) {
  await page.getByText(/^Recover drafts\b/).press('Enter')
  await page.getByText(text, { exact: true }).waitFor()
  await page.getByRole('button', { name: 'Restore draft' }).press('Enter')
}

async function beginRecovery({ page, hold }, action) {
  const endpoint = action === 'Stop' ? 'key' : 'unqueue'
  const release = hold(endpoint)
  if (action === 'Unqueue') await page.getByRole('button', { name: '1 queued', exact: true }).press('Enter')
  const label = action === 'Stop' ? 'Stop response (Esc)' : 'Cancel this queued message'
  const trigger = page.getByRole('button', { name: label, exact: true })
  const [request] = await Promise.all([requestFor(page, endpoint), action === 'Stop' ? trigger.click() : trigger.press('Enter')])
  const scope = { session: pane.id, thread: pane.thread, holdEpoch: chatEpoch }
  assert.deepEqual(request.postDataJSON(), action === 'Stop' ? { ...scope, key: 'Escape', stop: true } : scope)
  return text => release(action === 'Stop' ? { restored: text } : { text })
}

async function sendFromBox(page, box, thread, message) {
  await box.fill(message)
  const [request] = await Promise.all([requestFor(page, 'message'), box.press('Control+Enter')])
  assert.deepEqual(request.postDataJSON(), { session: pane.id, thread, message, send: request.postDataJSON().send })
}

async function refuse(page, hold, endpoint, act, json, status = 409) {
  const release = hold(endpoint)
  const [request] = await Promise.all([requestFor(page, endpoint), act()])
  release({ status, json })
  return request.postDataJSON()
}

async function checkRefusal(page, text, other) {
  const notice = page.getByText(text, { exact: true }).or(page.getByText(other, { exact: true }))
  await notice.first().waitFor()
  assert.equal(await notice.first().textContent(), text)
}

async function addMention(page, surface) {
  await page.locator('.composer textarea').blur()
  const rail = page.locator(surface === 'desktop Files' ? '.app-rail' : '.phone-tabbar')
  if (surface === 'compact Share') {
    await rail.getByRole('button', { name: 'More', exact: true }).click()
    await page.locator('.phone-more-menu').getByRole('menuitem', { name: 'Share', exact: true }).click()
    const share = page.locator('.share')
    await share.getByRole('button', { name: 'Select', exact: true }).click()
    await share.getByRole('button', { name: `Select ${fileName}`, exact: true }).click()
    const [request] = await Promise.all([requestFor(page, 'share/to-chat'),
      share.getByRole('button', { name: 'Send to chat', exact: true }).click()])
    assert.deepEqual(request.postDataJSON(), { id: sharedFile.id })
    return sharePath
  }
  await rail.getByRole('button', { name: 'Files', exact: true }).click()
  if (surface === 'desktop Files') {
    const files = page.locator('.explorer')
    await files.locator('.fx-row[data-path]').filter({ hasText: fileName }).click()
    await files.locator('.fx-toolbar').getByRole('button', { name: /^Add to .* message$/ }).click()
  } else {
    const files = page.locator('.xp')
    await files.getByRole('button', { name: 'Select', exact: true }).click()
    await files.getByRole('checkbox', { name: `Select ${fileName}`, exact: true }).check()
    await files.getByRole('button', { name: 'Add to chat', exact: true }).click()
  }
  return filePath
}

function checkAnswerSize() {
  const source = readFileSync(path.join(__dirname, 'src/askAnswerSize.ts'), 'utf8')
  const exports = {}
  runInNewContext(ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText, { exports })
  const cases = [
    {},
    { ['a'.repeat(14378)]: 'x'.repeat(1998) },
    { First: '界'.repeat(1500), Second: '界'.repeat(1500) },
    { 'How? 🦮': ['"\\\n\t\r\b\f', '\x01\x7f', '🦮', '\ud800'] },
    { 'Empty array': [], 'Typed and selected': 'Counts, Dates' },
  ]
  const [limit, sizes] = JSON.parse(execFileSync('python3', ['-c', `
import json, sys
sys.path.insert(0, sys.argv[1])
from ask_bridge import MAX_ANSWER
print(json.dumps([MAX_ANSWER, [len(json.dumps(answers).encode()) for answers in json.load(sys.stdin)]]))
`, path.join(__dirname, '../server')], { input: JSON.stringify(cases), encoding: 'utf8' }))
  assert.equal(exports.MAX_ANSWER, limit)
  assert.deepEqual(cases.map(exports.pythonJsonLength), sizes)
  console.log(`React ask answer size: ${cases.length} maps match Python.`)
}

async function main() {
  checkAnswerSize()
  const browser = await getBrowser()
  const context = browser.contexts()[0]
  const failures = []
  const run = async (name, width, options, test) => {
    try {
      await withChat(context, width, options, test)
      console.log(`ok ${width}px ${name}`)
    } catch (error) {
      failures.push(`${width}px ${name}`)
      console.error(`FAIL ${width}px ${name}`, error.message)
    }
  }
  try {
    if (!context || context.pages().length >= 3) throw new Error('The browser has no context or already has three tabs')
    const updating = 'Tether is updating. Wait a minute, then reload this page to answer.'
    const choice = { id: 'allow', label: 'Allow once', tone: 'primary' }
    const questions = [{ question: 'Which layout?', header: 'Layout', options: [{ label: 'Columns' }] }]
    const base = { id: 'fixture-bridge', nonce: 'fixture-nonce', waiting: 1, agent: null, tool: 'Fixture', choices: [choice] }
    const old = { id: base.id, nonce: base.nonce, questions, expires: 2000000000, idle: 60 }
    const scenarios = [
      ['old question payload', old],
      ['permission without detail', { ...base, kind: 'permission' }],
      ['question without choices', { ...base, choices: undefined, kind: 'ask', questions }],
      ['unknown kind', { ...base, kind: 'other' }],
      ['question list without questions', { ...base, kind: 'ask', questions: [] }],
      ['repeated question', { ...base, kind: 'ask', questions: [...questions, ...questions] }],
      ['repeated option label', { ...base, kind: 'ask', questions: [{ question: 'Which details?', header: 'Details',
        multiSelect: true, options: [{ label: 'Counts' }, { label: 'Counts' }] }] }],
      ['valid question', { ...base, kind: 'ask', questions }, 'Send answer'],
      ['valid plan', { ...base, kind: 'plan', plan: 'A fixture plan', choices: [{ ...choice, id: 'approve:auto', label: 'Approve · auto mode' }] }, 'Approve · auto mode'],
      ['valid permission', { ...base, kind: 'permission', detail: { title: 'Fixture tool', truncated: false } }, 'Allow once'],
    ]
    for (const [name, askBridge, button] of scenarios) {
      const initial = { state: 'Input needed', attention: { id: askBridge.id, reason: 'prompt', text: 'Waiting', askBridge } }
      await run(`Dock handles ${name}`, button ? 1280 : 320, { initial }, async ({ page }) => {
        if (button) {
          await page.locator('.bridge-dock').getByRole('button', { name: button, exact: true }).waitFor()
          return
        }
        const dock = page.getByRole('region', { name: 'Claude is waiting', exact: true })
        const status = dock.getByRole('status')
        await status.filter({ hasText: updating }).waitFor()
        assert.equal(await status.textContent(), updating)
        assert.equal(await dock.locator('button, input, textarea').count(), 0)
        assert(await dock.evaluate(node => node.scrollWidth <= node.clientWidth))
      })
    }
    for (const width of [320, 1280]) {
      const askBridge = { ...base, kind: 'ask', questions: [
        questions[0], { question: 'Which details?', header: 'Details', options: [{ label: 'Counts' }], multiSelect: true },
      ] }
      const initial = { state: 'Input needed', attention: { id: askBridge.id, reason: 'prompt', text: 'Waiting', askBridge } }
      await run('Dock applies answer rules and shows the server 400 text', width, { initial }, async ({ page, hold }) => {
        const dock = page.locator('.bridge-dock')
        const send = dock.getByRole('button', { name: 'Send answers', exact: true })
        const hint = dock.locator('p.ask-form-hint')
        const first = dock.getByRole('textbox', { name: 'Or write your own answer' })
        const second = dock.getByRole('textbox', { name: 'Add your own answer' })
        const cjk = '界'.repeat(1500)
        await first.fill(cjk)
        await second.fill(cjk)
        assert.equal(await send.isDisabled(), true)
        assert.equal(await hint.isVisible(), true)
        assert.equal(await hint.textContent(), 'Your answers are too long to send. Shorten your own answer.')
        assert(await dock.evaluate(node => node.scrollWidth <= node.clientWidth))
        if (askShots) {
          await hint.scrollIntoViewIfNeeded()
          await dock.screenshot({ path: path.join(askShots, `bridge-ask-too-long-${width}.png`) })
        }

        await second.fill(' (notes only) ')
        assert.equal(await send.isDisabled(), true)
        assert.equal(await hint.isVisible(), true)
        assert.equal(await hint.textContent(), 'Answer question 2 to send.')
        if (askShots) {
          await hint.scrollIntoViewIfNeeded()
          await dock.screenshot({ path: path.join(askShots, `bridge-ask-unanswered-${width}.png`) })
        }

        await second.fill('Dates')
        assert.equal(await send.isEnabled(), true)
        assert.equal(await hint.count(), 0)
        const error = 'The server refused these answers.'
        const submit = () => width === 320 ? second.press('Enter') : send.click()
        const request = await refuse(page, hold, 'ask-answer', submit, { error }, 400)
        assert.deepEqual(request.answers, { 'Which layout?': { other: cjk }, 'Which details?': { selected: [], other: 'Dates' } })
        const alert = dock.getByRole('alert')
        await alert.waitFor()
        assert.equal(await alert.textContent(), error)
        assert.equal(await second.inputValue(), 'Dates')
        await send.waitFor()
        assert.equal(await send.isEnabled(), true)
      })
    }
    await run('Quick Reply handles an old question payload', 1280,
      { initial: { state: 'Input needed', attention: { id: old.id, reason: 'prompt', text: 'Waiting', askBridge: old } },
        prefs: { sidePins: [{ pane: pane.id }] } }, async ({ page }) => {
        await page.locator('.side-pin-bubble, .pins-status-chip').click()
        await page.locator('.side-pin-action').click()
        const quick = page.locator('.side-pin-quick')
        const status = quick.getByRole('status')
        await status.filter({ hasText: updating }).waitFor()
        assert.equal(await status.textContent(), updating)
        assert.equal(await quick.locator('input, textarea, button[type=submit]').count(), 0)
      })
    if (process.env.PART === 'bridge-versions') {
      assert.deepEqual(failures, [])
      return
    }
    for (const width of [320, 1280]) {
      await run('composer send shows the guard refusal and keeps the draft', width, {}, async ({ page, box, hold }) => {
        const message = 'Composer text to keep'
        await box.fill(message)
        const { send, ...sent } = await refuse(page, hold, 'message', () => box.press('Control+Enter'), { error: applying, hold: true })
        assert.equal(typeof send, 'string')
        assert.deepEqual(sent, { session: pane.id, thread: pane.thread, message })
        await checkRefusal(page, applying, threadChanged)
        assert.equal(await box.inputValue(), message)
        await refuse(page, hold, 'message', () => box.press('Control+Enter'), { error: 'Conversation changed.' })
        await page.getByText(threadChanged, { exact: true }).waitFor()
        assert.equal(await box.inputValue(), message)
        const unsent = 'There is text in the Antigravity input box after the failed send. It may be Tether\'s message. ' +
          'Check it in the terminal before you send again.'
        await refuse(page, hold, 'message', () => box.press('Control+Enter'), { error: 'Conversation changed. ' + unsent, unsent })
        await page.getByText(threadChanged, { exact: true }).waitFor()
        const error = page.locator('.composer-error')
        await error.filter({ hasText: unsent }).getByRole('button', { name: 'Clear Claude’s input', exact: true }).waitFor()
        await refuse(page, hold, 'message', () => box.press('Control+Enter'),
          { error: 'An approval appeared during delivery. ' + unsent, unsent }, 503)
        await error.filter({ hasText: 'An approval appeared during delivery. ' + unsent })
          .getByRole('button', { name: 'Clear Claude’s input', exact: true }).waitFor()
        assert.equal(await page.locator('.failed-message').count(), 0)
        assert.equal(await box.inputValue(), message)
      })
      // B1038: a 409 that opens a new conversation keeps the unsent note, without Clear for the new input. The new
      // thread shows before the refusal (first pass) or arrives with the 409 refresh (second pass).
      for (const before of [true, false]) {
        await run(`unsent note survives a new conversation ${before ? 'before' : 'at'} the 409`, width, {},
          async ({ page, box, hold, advance }) => {
            const unsent = 'There is text in the Antigravity input box after the failed send. It may be Tether\'s message. ' +
              'Check it in the terminal before you send again.'
            await box.fill('Send that fails after its paste')
            const release = hold('message')
            await Promise.all([requestFor(page, 'message'), box.press('Control+Enter')])
            const moved = advance(second)
            if (before) await moved
            release({ status: 409, json: { error: 'Conversation changed. ' + unsent, unsent } })
            await moved
            const error = page.locator('.composer-error')
            await error.filter({ hasText: unsent }).waitFor()
            assert.equal(await error.textContent(), unsent)
            assert.equal(await error.getByRole('button').count(), 0, 'Clear would clear the new conversation input')
            assert.equal(await box.inputValue(), '')
          })
      }
      await run('Clear input shows the guard refusal and keeps the draft', width, {}, async ({ page, box, hold }) => {
        const message = 'Keep this while clearing terminal input'
        await box.fill(message)
        await refuse(page, hold, 'message', () => box.press('Control+Enter'),
          { error: 'Claude has a terminal draft.', draft: true }, 503)
        const clear = page.getByRole('button', { name: 'Clear Claude’s input', exact: true })
        // The button stays disabled until the refused send settles. A key on a disabled button sends nothing.
        await clear.and(page.locator(':enabled')).waitFor()
        assert.deepEqual(await refuse(page, hold, 'clear-draft', () => clear.press('Enter'),
          { error: staleScreen, hold: true }), { session: pane.id, thread: pane.thread, holdEpoch: chatEpoch })
        await checkRefusal(page, staleScreen, threadChanged)
        assert.equal(await box.inputValue(), message)
      })
      await run('Quick Reply shows the guard refusal and keeps the draft', width,
        { prefs: { sidePins: [{ pane: pane.id }] } }, async ({ page, hold }) => {
          await page.locator('.side-pin-bubble, .pins-status-chip').click()
          await page.locator('.side-pin-action').click()
          const quickBox = page.locator('.side-pin-quick textarea')
          const message = 'Quick reply to keep'
          await quickBox.fill(message)
          const { send, ...sent } = await refuse(page, hold, 'message', () => quickBox.press('Enter'),
            { error: applying, hold: true })
          assert.ok(send)
          assert.deepEqual(sent, { session: pane.id, thread: pane.thread, message })
          await checkRefusal(page, applying, chatChanged)
          assert.equal(await quickBox.inputValue(), message)
          await refuse(page, hold, 'message', () => quickBox.press('Enter'), { error: 'Conversation changed.' })
          await page.getByText(chatChanged, { exact: true }).waitFor()
          assert.equal(await quickBox.inputValue(), message)
        })
      await run('A Quick Reply closed during the delivery check does not touch the next one', width,
        { initial: working, prefs: { sidePins: [{ pane: pane.id }] } }, async ({ page, advance, hold }) => {
          await page.locator('.side-pin-bubble, .pins-status-chip').click()
          const toggle = page.locator('.side-pin-action')
          await toggle.click()
          const quickBox = page.locator('.side-pin-quick textarea')
          const said = { id: '9', text: 'First reply', role: 'user' }
          await quickBox.fill(said.text)
          await refuse(page, hold, 'message', () => quickBox.press('Enter'),
            { error: 'Tether pressed Enter, so delivery is unconfirmed.', draft: false, code: 'delivery-unconfirmed' }, 503)
          await page.locator('.side-pin-quick').getByText('Checking delivery…').waitFor()
          await toggle.click()
          await quickBox.waitFor({ state: 'detached' })
          await toggle.click()
          await quickBox.and(page.locator(':enabled')).fill('Second reply')
          await advance(pane.thread, { ...working, messages: [{ id: '8', text: 'The first one arrived', role: 'assistant', time }, { ...said, time: new Date().toISOString() }] })
          await page.waitForTimeout(4500)  // longer than the time between two reads of the check
          assert.equal(await quickBox.inputValue(), 'Second reply', 'The old check must not close or clear the new reply')
        })
      await run('same pane reset isolates drafts and offers explicit recovery', width, {}, async ({ page, box, advance }) => {
        await box.fill('Old conversation draft')
        await advance(second)
        assert.equal(await box.inputValue(), '', 'The new thread must start with an empty composer')
        assert(await box.evaluate(input => input === document.activeElement), 'A native reset must keep focus in the message box')
        await box.fill('New conversation draft')
        await advance(pane.thread)
        assert.equal(await box.inputValue(), 'Old conversation draft', 'Returning to the first thread loads its own draft')
        await advance(second)
        assert.equal(await box.inputValue(), 'New conversation draft')
        await page.reload({ waitUntil: 'domcontentloaded' })
        await page.getByText(second, { exact: true }).waitFor()
        assert.equal(await box.inputValue(), 'New conversation draft', 'Reload follows the chat thread even while the pane list is stale')
        await restore(page, 'Old conversation draft')
        assert.match(await box.inputValue(), /^New conversation draft\n+Old conversation draft$/)
      })

      await run('/clear keeps the focused message box ready for the next thread', width, {}, async ({ page, box, advance }) => {
        await box.fill('/clear')
        await page.getByRole('option', { name: /clear/i }).waitFor()
        const [request] = await Promise.all([requestFor(page, 'message'), box.press('Control+Enter')])
        assert.deepEqual(request.postDataJSON(), { session: pane.id, thread: pane.thread, message: '/clear', send: request.postDataJSON().send })
        await draftIs(page, box, '')
        await advance(second)
        assert(await box.evaluate(input => input === document.activeElement), 'A reset from the composer must retain focus')
        await page.keyboard.type('Ready after clear')
        await draftIs(page, box, 'Ready after clear')
      })

      for (const [label, thread] of [['null', null], ['pending', pendingThread]]) {
        const owner = { pending_thread: pendingThread }
        const initial = { initialThread: thread, initial: owner }
        await run(`first ID keeps the ${label} draft and focused input`, width, initial, async ({ page, box, advance }) => {
          await sendFromBox(page, box, thread, 'First prompt')
          await draftIs(page, box, '')
          await box.fill('Follow-up draft')
          const original = await box.elementHandle()
          await advance(second, owner)
          assert.equal(await box.inputValue(), 'Follow-up draft')
          assert(await box.evaluate((node, prior) => node === prior && node === document.activeElement, original),
            'The first ID must keep the same focused textarea')
          await original.dispose()
          await page.keyboard.type(' kept typing')
          await draftIs(page, box, 'Follow-up draft kept typing')
          await page.reload({ waitUntil: 'domcontentloaded' })
          await page.getByText(second, { exact: true }).waitFor()
          await draftIs(page, box, 'Follow-up draft kept typing')
        })

        await run(`late first send acknowledgement clears the ${label} draft after the first ID`, width, initial,
          async ({ page, box, advance, hold }) => {
            const release = hold('message')
            await sendFromBox(page, box, thread, 'First prompt')
            const original = await box.elementHandle()
            await advance(second, owner)
            assert(await box.evaluate((node, prior) => node === prior && node === document.activeElement, original),
              'The first ID must keep focus while the send response waits')
            await original.dispose()
            assert.equal(await box.inputValue(), 'First prompt')
            release()
            await draftIs(page, box, '')
            assert.equal(await page.getByText(/^Recover drafts\b/).isVisible(), false)
            await sendFromBox(page, box, second, 'Next prompt')
            await draftIs(page, box, '')
          })
      }

      await run('new process in the same pane gets a separate draft even before the first ID', width,
        { initialThread: null, initial: { pending_thread: pendingThread } }, async ({ page, box, advance }) => {
          await box.fill('Draft from first process')
          await advance(null, { pending_thread: otherProcess })
          assert.equal(await box.inputValue(), '', 'A second process must not inherit the earlier provisional draft')
          await page.getByText(/^Recover drafts\b/).waitFor()
          await box.fill('Draft from second process')
          await advance(second, { pending_thread: otherProcess })
          assert.equal(await box.inputValue(), 'Draft from second process')
          await restore(page, 'Draft from first process')
          assert.match(await box.inputValue(), /^Draft from second process\n+Draft from first process$/)
        })

      await run('a native reset to a provisional thread keeps the old draft separate', width,
        { initial: { pending_thread: pendingThread } }, async ({ page, box, advance }) => {
          const owner = { pending_thread: pendingThread }
          await box.fill('Draft before clear')
          await advance(pendingThread, owner)
          assert.equal(await box.inputValue(), '')
          await box.fill('Draft after clear')
          await advance(second, owner)
          assert.equal(await box.inputValue(), 'Draft after clear')
          await restore(page, 'Draft before clear')
          await draftIs(page, box, 'Draft after clear\n\nDraft before clear')
        })

      for (const [action, initial] of [['Stop', working], ['Unqueue', queued]]) {
        await run(`${action} merges with typing during the write`, width, { initial }, async fixture => {
          const { page, box } = fixture
          if (action === 'Unqueue') await box.fill('Earlier typing')
          const release = await beginRecovery(fixture, action)
          await box.fill('Latest typing')
          release('Recovered terminal text')
          await draftIs(page, box, action === 'Stop' ? 'Recovered terminal text\n\nLatest typing' : 'Latest typing\nRecovered terminal text')
        })

        await run(`late ${action} keeps recovered text in its first thread`, width, { initial }, async fixture => {
          const { page, box, advance } = fixture
          const release = await beginRecovery(fixture, action)
          await advance(second)
          await box.fill('Keep this other draft')
          release('Recovered after reset')
          await page.getByText(/^Recover drafts\b/).waitFor().catch(async error => {
            assert.equal(await box.inputValue(), 'Keep this other draft', 'The old response must leave the new draft alone')
            throw error
          })
          assert.equal(await box.inputValue(), 'Keep this other draft')
          await advance(pane.thread)
          assert.equal(await box.inputValue(), 'Recovered after reset')
        })
      }

      await run('reset closes the old preview and leaves uploads independent', width, {}, async ({ page, advance, hold, uploads }) => {
        const picker = page.locator('.composer input[type=file]').first()
        await picker.setInputFiles({ name: 'first.gif', mimeType: 'image/gif', buffer: Buffer.from(
          'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7', 'base64') })
        const preview = page.getByRole('button', { name: 'View first.gif', exact: true })
        const oldUrl = await preview.locator('img').getAttribute('src')
        assert.match(oldUrl, /^blob:/)
        const release = hold('upload')
        const [request] = await Promise.all([requestFor(page, 'upload'), picker.setInputFiles([file('held.txt'), file('queued.txt')])])
        assert.equal(decodeURIComponent(request.headers()['x-filename']), 'held.txt')
        await preview.click()
        const viewer = page.getByRole('dialog', { name: 'first.gif', exact: true })
        await viewer.waitFor()
        await advance(second)
        assert.equal(await viewer.isVisible(), false, 'An open preview belongs to the old composer')
        await page.waitForFunction(url => window.revokedDraftFixtureUrls.includes(url), oldUrl)
        await picker.setInputFiles(file('fresh.txt'))
        await page.getByRole('button', { name: 'Remove fresh.txt', exact: true }).waitFor()
        release()
        const response = await request.response()
        await response?.finished()
        assert.deepEqual(uploads, [
          { name: 'first.gif', session: pane.id, thread: pane.thread },
          { name: 'held.txt', session: pane.id, thread: pane.thread },
          { name: 'fresh.txt', session: pane.id, thread: second },
        ])
        const [send] = await Promise.all([requestFor(page, 'message'), page.getByRole('button', { name: 'Send message', exact: true }).click()])
        assert.deepEqual(send.postDataJSON(), { session: pane.id, thread: second, message: '/fixture/uploads/fresh.txt', send: send.postDataJSON().send })
        await page.getByRole('button', { name: 'Remove fresh.txt', exact: true }).waitFor({ state: 'hidden' })
      })
    }
    for (const [width, surface] of [[1280, 'desktop Files'], [320, 'compact Files'], [320, 'compact Share']]) {
      await run(`${surface} sends its mention to the visible conversation despite a stale pane list`, width, {},
        async ({ page, box, advance }) => {
          await box.fill('Old conversation draft')
          await advance(second)
          await box.fill('Current conversation draft')
          const added = await addMention(page, surface)
          await box.waitFor({ state: 'visible' })
          await draftIs(page, box, `Current conversation draft @"${added}" `)
          await advance(pane.thread)
          assert.equal(await box.inputValue(), 'Old conversation draft', 'The mention must stay out of the old thread')
        })
    }
    await run('first ID keeps an in-flight attachment and binds the next queued upload to the resolved thread', 1280,
      { initialThread: pendingThread, initial: { pending_thread: pendingThread } }, async ({ page, advance, hold, uploads }) => {
        const picker = page.locator('.composer input[type=file]').first()
        const release = hold('upload')
        await Promise.all([requestFor(page, 'upload'), picker.setInputFiles([file('first.txt'), file('second.txt')])])
        await advance(second, { pending_thread: pendingThread })
        release()
        await page.getByRole('button', { name: 'Remove first.txt', exact: true }).waitFor()
        await page.getByRole('button', { name: 'Remove second.txt', exact: true }).waitFor()
        assert.deepEqual(uploads, [
          { name: 'first.txt', session: pane.id, thread: pendingThread },
          { name: 'second.txt', session: pane.id, thread: second },
        ])
      })
    await run('send clears only the attachments it submitted', 1280, {}, async ({ page, box, hold }) => {
      const picker = page.locator('.composer input[type=file]').first()
      await picker.setInputFiles(file('submitted.txt'))
      const sent = page.getByRole('button', { name: 'Remove submitted.txt', exact: true })
      await sent.waitFor()
      await box.fill('Send with the first file')
      const release = hold('message')
      const [request] = await Promise.all([requestFor(page, 'message'), page.getByRole('button', { name: 'Send message', exact: true }).click()])
      assert.equal(request.postDataJSON().message, '/fixture/uploads/submitted.txt Send with the first file')
      await picker.setInputFiles(file('next.txt'))
      const next = page.getByRole('button', { name: 'Remove next.txt', exact: true })
      await next.waitFor()
      release()
      await sent.waitFor({ state: 'hidden' })
      await next.waitFor()
      await draftIs(page, box, '')
    })
    await run('legacy pane draft needs explicit recovery', 320, {
      prefs: { drafts: { [pane.id]: { text: 'Legacy pane draft', at: Date.now() / 1000 } } },
    }, async ({ page, box }) => {
      await page.getByText(/^Recover drafts\b/).waitFor()
      assert.equal(await box.inputValue(), '')
      await restore(page, 'Legacy pane draft')
      await draftIs(page, box, 'Legacy pane draft')
    })
  } finally {
    await browser.close()
  }
  assert.deepEqual(failures, [])
}

module.exports = { addMention, fileName, filePath }
if (require.main === module) main().catch(error => { console.error(error); process.exitCode = 1 })
