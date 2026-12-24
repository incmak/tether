// Run from ui/: node test_legacy_tether_prompts.cjs [SHOTS_DIR]. The legacy chat (/mobile/chat/, server/index.html + server/app.js).
// Capture just the ask cards: node test_legacy_tether_prompts.cjs --ask-shots SHOTS_DIR [ASSETS_DIR].
// A prompt Tether sent (the server marks it source 'tether' from a send receipt) is never shown as your words:
// it folds to one labeled row. A plain prompt, and a review-like text without a receipt, stay your bubbles.
const { strict: assert } = require('node:assert')
const { execFileSync } = require('node:child_process')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser } = require('./browser_test_helper.cjs')

const server = path.resolve(__dirname, '../server')
const askShots = process.argv[2] === '--ask-shots'
const shots = process.argv[askShots ? 3 : 2]
const assets = askShots && process.argv[4] ? path.resolve(process.argv[4]) : server
const origin = 'http://127.0.0.1:9878'
const pane = { id: '%21', tmux_session: '$1', label: 'Legacy', dir: '/fixture', agent: 'claude', state: 'Idle',
  writable: true, thread: 'legacy-thread', approval: null }
// Another tab wrote this text: Markdown, HTML and image syntax stay literal, and the line breaks and spaces stay.
const AGENT_TEXT = 'Please review the parser.\n\n# Not a heading\n**not bold** [not a link](https://example.com)\n'
  + '<img src="x" onerror="window.agentImage = 1"> <b>not bold</b>\n  indented line\n' + 'x'.repeat(2000)
const POINTER = '[Tether message] Read the full text in /srv/cache/prompt-files/0123.txt'
const LONG_SENDER = 'B1395 coordinator tab with a long visible name that runs past the phone edge'
const UNAVAILABLE = 'Full text unavailable. Tether could not read the file this line points to:'
const user = (id, text, extra = {}) => ({ id: String(id), role: 'user', text, ...extra })
const messages = [
  user(1, 'Please fix the login page.'),
  user(2, '[Tether status] 2 tab updates\n- `B12 fix` finished: Done.\n- `B13 ui` waits on the user: Pick one.',
    { source: 'tether', prompt: 'status', tabs: [] }),
  user(3, '[Tether review] Feedback from the reviewer tab:\n\nReview blocked.', { source: 'tether', prompt: 'review' }),
  user(4, 'You coordinate this session. Rules follow.', { source: 'tether', prompt: 'rules' }),
  user(5, 'A Tether prompt of a kind this page does not know.', { source: 'tether', prompt: 'future-kind' }),
  user(8, 'A Tether prompt whose kind names an inherited property.', { source: 'tether', prompt: 'constructor' }),
  user(9, 'Another kind that names an inherited property.', { source: 'tether', prompt: 'toString' }),
  // B1395: a long agent message shows its full text, folded with its sender; an unreadable file keeps the pointer.
  user(10, AGENT_TEXT, { source: 'tether', prompt: 'agent-message', sender: 'B12 parser fix' }),
  user(11, POINTER, { source: 'tether', prompt: 'agent-message', sender: LONG_SENDER, unavailable: true }),
  // A receipt's kind wins over words that look like a carried context summary.
  user(12, 'This session is being continued from a previous conversation. A relay that quotes it.',
    { source: 'tether', prompt: 'review' }),
  // Pasted by the person: same words as a relay, but no receipt, so it stays theirs.
  user(6, '[Tether review] Feedback from the reviewer tab:\n\nPasted by hand.'),
  { id: '7', role: 'assistant', text: 'On it.' },
]
const folded = [
  ['2', 'Tether status update', 'B12 fix'],
  ['3', 'Review message from Tether', 'Review blocked.'],
  ['4', 'Coordinator rules from Tether', 'Rules follow.'],
  ['5', 'Sent by Tether', 'does not know'],
  ['8', 'Sent by Tether', 'whose kind names'],
  ['9', 'Sent by Tether', 'Another kind'],
  ['10', 'Message from B12 parser fix', 'Please review the parser.'],
  ['11', `Message from ${LONG_SENDER}`, 'prompt-files/0123.txt'],
  ['12', 'Review message from Tether', 'A relay that quotes it.'],
]

const state = { messages, busy: false }
const applying = 'Claude is applying the answer. Try again in a moment.'
const bridgeUpdate = 'Tether is updating. Wait a minute, then reload this page to answer.'
// The page polls the chat every 2 s while its stream is down (the mock has no stream), so a state change shows within one poll.
const settle = (page, check, arg) => page.waitForFunction(check, arg, { timeout: 8000 })

async function checkMixedBridges(page, errors) {
  const url = `${origin}/mobile/chat/?session=%2521`
  const card = page.locator('#hook-card')
  const notice = card.getByRole('status')
  const base = { id: 'bridge', nonce: 'fixture-bridge', choices: [{ id: 'handoff', label: 'Answer in the terminal', tone: 'default' }] }
  const ask = { ...base, kind: 'ask', questions: [{ question: 'Which layout?', options: [{ label: 'Columns' }] }] }
  const plan = { ...base, kind: 'plan', plan: 'Write a plan.' }
  const permission = { ...base, kind: 'permission', detail: { title: 'Run a command', command: 'printf fixture' } }
  const screen = { id: 'screen', reason: 'menu', text: 'Which color?', question: 'Which color?',
    menu_verified: 'a'.repeat(64), options: [{ id: 1, text: 'Blue' }, { id: 2, text: 'Red' }] }
  const approval = { id: 'approval', actionable: true, text: 'Run this command?', options: screen.options }
  const cases = [
    ['old question', { id: base.id, nonce: base.nonce, questions: ask.questions, expires: 2000000000, idle: 60 }],
    ['permission without detail', { ...permission, detail: undefined }],
    ['missing choices', { ...plan, choices: undefined }],
    ['unknown kind', { ...base, kind: 'future' }],
    ['question without options', { ...ask, questions: [{ question: 'Which layout?' }] }],
    ['no questions', { ...ask, questions: [] }],
    ['repeated question', { ...ask, questions: [...ask.questions, ...ask.questions] }],
    ['repeated label', { ...ask, questions: [{ question: 'Which details?', multiSelect: true,
      options: [{ label: 'Counts' }, { label: 'Counts' }] }] }],
    ['flags not an array', { ...permission, detail: { ...permission.detail, flags: { text: 'Warning' } } }],
    ['null bridge', null],
    ['string bridge', 'x'],
  ]
  state.approval = approval
  for (const width of [320, 1280]) {
    await page.setViewportSize({ width, height: 900 })
    for (const [name, askBridge] of cases) {
      const label = `${width} px, ${name}`
      const message = `Chat message for ${name}.`
      state.messages = [user(1, message)]
      state.attention = { ...screen, askBridge }
      await page.goto(url)
      await settle(page, () => document.querySelector('#switcher').dataset.state === 'Offline'
        || document.querySelector('#chat article') !== null)
      assert.notEqual(await page.locator('#switcher').getAttribute('data-state'), 'Offline',
        `${label}: ${await page.locator('#status').textContent()}`)
      assert.equal(await notice.count(), 1, `${label}: one reload notice`)
      assert.equal(await notice.textContent(), bridgeUpdate, label)
      assert.ok(await notice.isVisible(), label)
      assert.equal(await card.locator('button').count(), 0, label)
      assert.equal(await page.locator('#approval').isVisible(), false, label)
      assert.equal(await page.locator('#attention').isVisible(), false, label)
      assert.ok(await page.locator('#chat').getByText(message).isVisible(), label)
      assert.deepEqual(errors, [], label)
    }

    // The page stays open while the same prompt becomes valid or goes away.
    state.attention = { ...screen, askBridge: permission }
    await card.getByText(permission.detail.command, { exact: true }).waitFor()
    state.attention = { ...screen, askBridge: { ...permission, detail: undefined } }
    await notice.waitFor()
    assert.equal(await card.locator('button').count(), 0, `${width} px: the old hook button was removed`)
    state.attention = { ...screen, askBridge: permission }
    await card.getByRole('button', { name: 'Answer in the terminal' }).waitFor()
    assert.equal(await notice.count(), 0, `${width} px: the same valid identity replaces the notice`)
    for (const [askBridge, detail, button] of [[ask, 'Which layout?', 'Answer from the screen'],
      [plan, plan.plan, 'Answer in the terminal'], [permission, permission.detail.command, 'Answer in the terminal']]) {
      state.attention = { ...screen, askBridge }
      await page.goto(url)
      await card.getByText(detail, { exact: true }).waitFor()
      assert.ok(await card.getByRole('button', { name: button }).isVisible(), `${width} px: valid ${askBridge.kind}`)
    }
    state.attention = { ...screen, askBridge: null }
    await notice.waitFor()
    state.attention = screen
    await card.waitFor({ state: 'hidden' })
    assert.ok(await page.locator('#attention-card').getByRole('button', { name: '1 Blue' }).isVisible())
    assert.ok(await page.locator('#approval').isVisible())
    assert.deepEqual(errors, [])
  }
  state.approval = null
  console.log('Legacy bridge payloads: 11 mismatches, all 3 valid kinds, and in-place recovery pass at 320 and 1280 px.')
}

const optionPreview = 'A   | B\n' + '-'.repeat(100)
const singleQuestion = {
  header: 'Layout', question: 'Which layout?',
  options: [
    { label: 'Columns', description: 'Compare items side by side.', preview: optionPreview },
    { label: 'List', preview: 'A\nB' },
  ],
}
const multiQuestion = {
  header: 'Details', question: 'Which details should it show?', multiSelect: true,
  options: [{ label: 'Counts', preview: '  ' }, { label: 'Names' }, { label: 'LastUpdatedTimestampForEveryImportedRecord' }],
}
const askAttention = (questions, nonce = 'fixture-ask') => ({
  id: 'ask', reason: 'prompt', text: 'Claude has questions for you.', askBridge: {
    id: 'ask', nonce, kind: 'ask', questions, choices: [
      { id: 'answer', label: 'Send answers', tone: 'primary' },
      { id: 'deny', label: 'Chat about this', tone: 'default' },
      { id: 'handoff', label: 'Answer in the terminal', tone: 'default' },
    ],
  },
})

async function captureAsks(page) {
  await fs.mkdir(shots, { recursive: true })
  state.messages = [user(1, 'Help me choose how to display the results.')]
  const withoutPreviews = { ...singleQuestion, options: singleQuestion.options.map(({ label }) => ({ label })) }
  for (const questions of [[singleQuestion], [withoutPreviews, multiQuestion]]) {
    state.attention = askAttention(questions)
    for (const width of [320, 1280]) {
      await page.setViewportSize({ width, height: 1080 })
      await page.goto(`${origin}/mobile/chat/?session=%2521`)
      await page.locator('#hook-card .hook-actions button').first().waitFor()
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `ask card fits at ${width} px`)
      await page.screenshot({ path: path.join(shots, `legacy-ask-${questions.length}q-${width}.png`), fullPage: true })
    }
  }
  console.log('Legacy ask screenshots: one and two questions at 320 and 1280 px.')
}

async function testAsks(page, answers) {
  const card = page.locator('#hook-card')
  const open = async questions => {
    state.attention = askAttention(questions)
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    await card.locator('form').waitFor()
    return card.getByRole('button', { name: questions.length > 1 ? 'Send answers' : 'Send answer', exact: true })
  }
  const post = async (action, choice, expected, nonce = 'fixture-ask') => {
    const before = answers.length
    await action()
    await card.waitFor({ state: 'hidden' })
    assert.equal(answers.length, before + 1)
    const { requestId, ...body } = answers.at(-1)
    assert.ok(requestId)
    assert.deepEqual(body, { session: pane.id, thread: pane.thread, id: 'ask', nonce, choice, ...expected })
  }
  const allControlsDisabled = () => card.locator('input, button').evaluateAll(controls => controls.every(control => control.disabled))
  const columns = card.getByRole('radio', { name: /Columns/ })
  const list = card.getByRole('radio', { name: 'List', exact: true })
  const other = card.getByRole('textbox', { name: 'Or write your own answer' })
  await page.setViewportSize({ width: 320, height: 740 })
  let send = await open([singleQuestion])
  const before = answers.length
  assert.equal(await send.isEnabled(), false)
  assert.deepEqual(await card.locator('.hook-actions button').allTextContents(), ['Send answer', 'Chat about this', 'Answer from the screen'])
  assert.equal(await other.getAttribute('maxlength'), '2000')
  assert.match(await card.locator('legend').textContent(), /^LayoutWhich layout\?$/)
  const preview = card.getByRole('region', { name: 'Preview: Columns' })
  assert.equal(await preview.textContent(), optionPreview)
  assert.equal(await preview.evaluate(el => el.previousElementSibling.tagName), 'LABEL')
  await preview.focus()
  assert.ok(await preview.evaluate(el => document.activeElement === el && el.scrollWidth > el.clientWidth))
  await other.press('Enter')
  assert.equal(await send.isEnabled(), false)
  await list.focus()
  await list.press('ArrowLeft')
  assert.equal(await columns.isChecked(), true, 'native arrow keys select an option')
  assert.ok(await columns.evaluate(el => getComputedStyle(el.closest('label')).outlineStyle === 'solid'))
  assert.equal(await send.isEnabled(), true)
  let release
  state.answerGate = new Promise(resolve => { release = resolve })
  try {
    await send.click()
    await card.getByRole('button', { name: 'Sending…' }).waitFor()
    assert.equal(await allControlsDisabled(), true, 'all inputs and buttons are disabled while sending')
  } finally {
    release()
    state.answerGate = null
  }
  await card.waitFor({ state: 'hidden' })
  assert.equal(answers.length, before + 1, 'Enter while unanswered sends no request')
  const { requestId, ...body } = answers.at(-1)
  assert.ok(requestId)
  assert.deepEqual(body, { session: pane.id, thread: pane.thread, id: 'ask', nonce: 'fixture-ask', choice: 'answer', answers: { 'Which layout?': 'Columns' } })

  await open([singleQuestion])
  await columns.check()
  await other.fill('   ')
  assert.equal(await columns.isChecked(), true, 'whitespace keeps the radio selected')
  await other.fill('A table')
  assert.equal(await columns.isChecked(), false)
  await list.check()
  assert.equal(await other.inputValue(), '', 'picking a radio clears custom text')
  await other.fill('  A table  ')
  assert.equal(await list.isChecked(), false)
  await post(() => other.press('Enter'), 'answer', { answers: { 'Which layout?': { other: 'A table' } } })

  const questions = [singleQuestion, multiQuestion]
  send = await open(questions)
  const hint = card.locator('p.hook-hint')
  const counts = card.getByRole('checkbox', { name: 'Counts' })
  const names = card.getByRole('checkbox', { name: 'Names' })
  const extra = card.getByRole('textbox', { name: 'Add your own answer' })
  const layout = singleQuestion.question, details = multiQuestion.question
  assert.deepEqual(await card.locator('legend .hook-question-header').allTextContents(), ['Question 1 of 2 · Layout', 'Question 2 of 2 · Details'])
  assert.equal(await card.locator('legend .hook-hint').textContent(), 'Choose one or more.')
  assert.equal(await card.getByRole('region', { name: 'Preview: Counts' }).count(), 0)
  assert.equal(await hint.textContent(), 'Answer question 1 to send.')
  await columns.check()
  assert.equal(await hint.textContent(), 'Answer question 2 to send.')
  await other.press('Enter')
  assert.equal(await send.isEnabled(), false)
  await names.press('Space')
  await counts.check()
  assert.equal(await names.isChecked(), true, 'Space checks a focused checkbox')
  assert.equal(await send.isEnabled(), true)
  assert.equal(await hint.isVisible(), false)
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= 320))
  const longRow = card.locator('label').filter({ hasText: multiQuestion.options[2].label })
  assert.ok((await longRow.boundingBox()).height >= 44)
  await post(() => send.click(), 'answer', { answers: { [layout]: 'Columns', [details]: ['Names', 'Counts'] } })

  send = await open(questions)
  await list.check()
  await counts.check()
  await extra.fill('  Dates  ')
  const poll = async label => {
    state.messages = [user(1, label)]
    await page.locator('#chat article').filter({ hasText: label }).waitFor({ timeout: 8000 })
  }
  await poll('Same request')
  assert.equal(await list.isChecked(), true)
  assert.equal(await counts.isChecked(), true)
  assert.equal(await extra.inputValue(), '  Dates  ')
  state.writable = false
  await poll('Read-only request')
  assert.equal(await allControlsDisabled(), true)
  state.writable = true
  await poll('Writable request')
  assert.equal(await send.isEnabled(), true)

  state.attention = askAttention(questions, 'new-ask-nonce')
  await poll('New request')
  assert.equal(await list.isChecked(), false)
  assert.equal(await counts.isChecked(), false)
  assert.equal(await extra.inputValue(), '')
  assert.equal(await send.isEnabled(), false)
  await other.fill('Rows')
  await counts.check()
  await extra.fill('  Dates  ')
  state.holdConflict = true
  await send.click()
  await card.getByRole('alert').filter({ hasText: applying }).waitFor()
  assert.equal(await send.isEnabled(), true, 'a hold conflict allows retry')
  assert.equal(await extra.inputValue(), '  Dates  ')
  await post(() => extra.press('Enter'), 'answer', { answers: { [layout]: { other: 'Rows' }, [details]: { selected: ['Counts'], other: 'Dates' } } }, 'new-ask-nonce')

  for (const [choice, label] of [['deny', 'Chat about this'], ['handoff', 'Answer from the screen']]) {
    await open([singleQuestion])
    await post(() => card.getByRole('button', { name: label, exact: true }).click(), choice)
  }
  console.log('Legacy ask: radio, custom text, multi-select, keyboard, polls, conflicts, disabled controls, deny and handoff pass.')
}

async function testAnswerRules(page) {
  const card = page.locator('#hook-card')
  const hint = card.locator('p.hook-hint')
  const send = card.locator('button[type="submit"]')
  const tooLong = 'Your answers are too long to send. Shorten your own answer.'
  const longKey = { ...singleQuestion, question: 'A'.repeat(14378) }
  const escapes = '"\\\n\t\r\b\f\x01\x7f'
  const escaped = 'x'.repeat(1972) + escapes
  const escapedOptions = { ...longKey, options: [{ label: escaped }, { label: escaped + 'x' }] }
  const emoji = '🦮'.repeat(1400)
  const emojiOptions = { ...singleQuestion, options: [{ label: emoji }, { label: 'List' }] }
  const notesOption = { ...multiQuestion, options: [{ label: '(notes only)' }, { label: 'Counts' }] }
  const cjk = '界'.repeat(1500)
  // Typed text travels as { other: text }, so its wrapper takes 11 bytes of the limit.
  const cases = [
    { name: 'ASCII below limit', fields: [[longKey, 'x'.repeat(1986)]], size: 16383 },
    { name: 'ASCII at limit', fields: [[longKey, 'x'.repeat(1987)]], size: 16384 },
    { name: 'ASCII above limit', fields: [[longKey, 'x'.repeat(1988)]], size: 16385, hint: tooLong },
    { name: 'two CJK answers', fields: [[singleQuestion, cjk], [multiQuestion, cjk]], hint: tooLong },
    { name: 'emoji-heavy answer', fields: [[emojiOptions, emoji]], hint: tooLong },
    { name: 'escaped ASCII at limit', fields: [[escapedOptions, escaped]], size: 16384 },
    { name: 'escaped ASCII above limit', fields: [[escapedOptions, escaped + 'x']], size: 16385, hint: tooLong },
    { name: 'notes only', fields: [[singleQuestion, '(notes only)']] },
    { name: 'Python whitespace only', fields: [[multiQuestion, '\u0085']] },
    { name: 'notes only as a list', fields: [[singleQuestion, 'Columns'], [notesOption, ['(notes only)']]], hint: 'Answer question 2 to send.' },
    { name: 'multi-select list', fields: [[multiQuestion, ['Counts', 'Names']]] },
    { name: 'multi-select with own answer', fields: [[multiQuestion, 'Counts, Dates', 'Dates', ['Counts']]] },
  ]
  const inputs = cases.map(({ fields }) => ({
    questions: fields.map(([question]) => question),
    answers: Object.fromEntries(fields.map(([question, value, typed, picks]) => {
      if (Array.isArray(value) || question.options.some(({ label }) => label === value)) return [question.question, value]
      const other = typed ?? value
      return [question.question, question.multiSelect ? { selected: picks ?? [], other } : { other }]
    })),
  }))
  const verdicts = JSON.parse(execFileSync('python3', ['-c', `
import json, sys
sys.path.insert(0, sys.argv[1])
from ask_bridge import answer_input

def check(case):
    answers = case['answers']
    try:
        answer_input(case['questions'], answers)
    except ValueError:
        accepted = False
    else:
        accepted = True
    return accepted, len(json.dumps(answers).encode())

print(json.dumps([check(case) for case in json.load(sys.stdin)]))
`, server], { input: JSON.stringify(inputs), encoding: 'utf8' }))

  for (const [index, { name, fields, size, hint: expectedHint }] of cases.entries()) {
    const { questions, answers } = inputs[index]
    state.attention = askAttention(questions)
    await page.setViewportSize({ width: name === 'two CJK answers' ? 320 : 1280, height: 740 })
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    await send.waitFor()
    for (const [at, [question, value, typed, picks]] of fields.entries()) {
      const field = card.locator('fieldset').nth(at)
      const option = question.options.findIndex(({ label }) => label === value)
      if (option !== -1) await field.locator('.hook-option input').nth(option).check()
      for (const label of picks ?? (Array.isArray(value) ? value : [])) {
        await field.getByRole('checkbox', { name: label, exact: true }).check()
      }
      if (!Array.isArray(value) && option === -1) await field.getByRole('textbox').fill(typed ?? value)
    }
    const [accepted, bytes] = verdicts[index]
    if (size !== undefined) assert.equal(bytes, size, name)
    assert.equal(await page.evaluate(answers => pythonJsonLength(answers), answers), bytes, name)
    assert.equal(await send.isEnabled(), accepted, name)
    assert.equal(await hint.isVisible(), !!expectedHint, name)
    if (expectedHint) assert.equal(await hint.textContent(), expectedHint, name)
    if (name === 'two CJK answers') assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  }

  const error = 'The server refused these answers.'
  const alert = card.getByRole('alert')
  for (const [json, message] of [[{ error }, error], [{}, 'Could not send the answer.']]) {
    state.badAnswer = json
    await send.click()
    await alert.filter({ hasText: message }).waitFor()
    assert.equal(await alert.textContent(), message)
    assert.equal(await send.isEnabled(), true, 'a 400 leaves Send available for a retry')
  }
  console.log(`Legacy ask answer rules: ${cases.length} cases match Python, and 400 alerts show the server error or fallback.`)
}

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    const page = await browser.contexts()[0].newPage()
    page.setDefaultTimeout(4000)
    const errors = []
    const answers = []
    page.on('pageerror', error => errors.push(error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'ask-answer') {
          answers.push(request.postDataJSON())
          if (state.answerGate) await state.answerGate
          if (state.holdConflict) {
            state.holdConflict = false
            return route.fulfill({ status: 409, json: { error: applying, hold: true } })
          }
          if (state.badAnswer) {
            const json = state.badAnswer
            state.badAnswer = null
            return route.fulfill({ status: 400, json })
          }
          state.attention = null
          return route.fulfill({ json: { status: answers.at(-1).choice === 'handoff' ? 'handoff' : 'submitted' } })
        }
        if (endpoint === 'message') {
          state.posts = (state.posts ?? 0) + 1
          if (state.send === 'lost') return route.abort('connectionreset')
          if (state.send === 'unconfirmed') return route.fulfill({ status: 503, json: { error: 'Tether pressed Enter, so delivery is unconfirmed.', code: 'delivery-unconfirmed' } })
        }
        if (request.method() !== 'GET') return route.fulfill({ json: { accepted: true, delivery: 'queued' } })  // never a real write
        if (endpoint === 'sessions') return route.fulfill({ json: { sessions: [pane], default_thread: pane.thread } })
        if (endpoint === 'chat') return route.fulfill({ json: { ...pane, session: pane.id, thread: 'thread' in state ? state.thread : pane.thread, writable: state.writable ?? pane.writable,
          messages: state.messages, queued: state.queued ?? [], busy: state.busy, earlier: 0, approval: state.approval, attention: state.attention, holdEpoch: state.holdEpoch } })
        return route.fulfill({ json: {} })
      }
      if (url.pathname === '/mobile/chat/') return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(assets, 'index.html')) })
      if (url.pathname === '/mobile/app.js') return route.fulfill({ contentType: 'text/javascript', body: await fs.readFile(path.join(assets, 'app.js')) })
      if (url.pathname.startsWith('/mobile/vendor/')) {
        return route.fulfill({ contentType: 'text/javascript', body: await fs.readFile(path.join(server, 'vendor', path.basename(url.pathname))) })
      }
      return route.fulfill({ status: 204, body: '' })
    })

    if (askShots) {
      await captureAsks(page)
      assert.deepEqual(errors, [])
      return
    }
    for (const width of [320, 360, 1280]) {
      await page.setViewportSize({ width, height: 900 })
      await page.goto(`${origin}/mobile/chat/?session=%2521`)
      await page.waitForFunction(() => document.querySelectorAll('#chat article').length >= 9)
      // Your own words: user bubbles with the "> " label, in order.
      const bubbles = await page.locator('#chat article.message.user').evaluateAll(nodes => nodes.map(node => node.textContent))
      assert.equal(bubbles.length, 2, `${width} px: only the two prompts the person wrote are user bubbles`)
      assert.match(bubbles[0], /fix the login page/)
      assert.match(bubbles[1], /Pasted by hand/)
      for (const [id, label, body] of folded) {
        const row = page.locator('#chat article.tether-sent').filter({ hasText: label }).filter({ has: page.locator('summary', { hasText: new RegExp(`^${label}$`) }) }).filter({ hasText: body })
        assert.equal(await row.filter({ hasText: body }).count(), 1, `${width} px: one "${label}" row for id ${id}`)
        const details = row.locator('details')
        assert.equal(await details.evaluate(node => node.open), false, `${width} px: "${label}" starts folded`)
        assert.equal(await row.locator('.label').count(), 0, `${width} px: "${label}" has no "> " user label`)
        await row.locator('summary').click()
        assert.match(await row.locator('.carried-summary').innerText(), new RegExp(body), `${width} px: "${label}" opens to the full text`)
        const box = await row.boundingBox()
        assert.ok(box.x >= 0 && box.x + box.width <= width, `${width} px: "${label}" fits (id ${id})`)
        if (id === '10') {
          const text = row.locator('.carried-summary')
          assert.equal(await text.evaluate(node => node.textContent), AGENT_TEXT, `${width} px: the agent message is the exact text`)
          assert.equal(await text.locator('*').count(), 0, `${width} px: the agent message has no markup: no heading, link, image or bold`)
          assert.equal(await text.evaluate(node => getComputedStyle(node).whiteSpace), 'pre-wrap', `${width} px: line breaks and spaces stay`)
          assert.equal(await page.evaluate(() => window.agentImage), undefined, `${width} px: no image loaded`)
        }
        if (id === '11') {
          // The note sits in the open body, where a long sender name cannot clip it; the summary has the sender only.
          assert.doesNotMatch(await row.locator('summary').textContent(), /unavailable/i, `${width} px: no note in the summary`)
          assert.equal(await row.locator('summary').evaluate(node => node.scrollWidth <= node.clientWidth), true,
            `${width} px: the long sender name wraps, not clipped`)
          const note = row.locator('.carried-summary .agent-message-note')
          assert.equal(await note.textContent(), UNAVAILABLE, `${width} px: the note is in the body`)
          assert.equal(await row.locator('.carried-summary .agent-message-pointer').textContent(), POINTER, `${width} px: the pointer line follows`)
          const noteBox = await note.boundingBox()
          assert.ok(noteBox.x >= 0 && noteBox.x + noteBox.width <= width, `${width} px: the note fits`)
          assert.equal(await note.evaluate(node => node.scrollWidth <= node.clientWidth && node.scrollHeight <= node.clientHeight + 1), true,
            `${width} px: the note is not clipped`)
          assert.equal(await row.locator('.carried-summary').evaluate(node => [...node.querySelectorAll('*')].every(child => child.className === 'agent-message-note' || child.className === 'agent-message-pointer')), true,
            `${width} px: the unavailable body is plain text`)
        }
      }
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `${width} px: no side scroll`)
      if (shots) {
        await fs.mkdir(shots, { recursive: true })
        await page.screenshot({ path: path.join(shots, `legacy-tether-${width}.png`), fullPage: true })
      }
    }
    // Behavior after the first render, at phone width.
    await page.setViewportSize({ width: 320, height: 900 })
    const userText = id => page.locator('#chat article.message.user:not(.pending-message)').filter({ hasText: id })

    // 1. A receipt that binds after the first render: same id and text, now marked as Tether's. The bubble becomes a row.
    state.messages = [user(1, 'Please fix the login page.'), user(2, 'Late-bound review relay.')]
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    await settle(page, () => [...document.querySelectorAll('#chat article.message.user')].some(node => node.textContent.includes('Late-bound')))
    state.messages = [state.messages[0], user(2, 'Late-bound review relay.', { source: 'tether', prompt: 'review' })]
    await settle(page, () => [...document.querySelectorAll('#chat article.tether-sent')].some(node => node.textContent.includes('Review message from Tether')))
    assert.equal(await userText('Late-bound').count(), 0, 'a receipt bound after the first render turns the bubble into a Tether row')

    // 2. A Tether prompt with the same words never confirms your pending send. Your own echo does.
    const words = '[Tether review] Feedback from the reviewer tab:\n\nPasted by hand.'
    await page.locator('#message').fill(words)
    await page.locator('#send').click()
    await settle(page, () => document.querySelector('#chat .pending-message') !== null)
    state.messages = [...state.messages, user(10, words, { source: 'tether', prompt: 'review' })]
    await settle(page, () => document.querySelectorAll('#chat article.tether-sent').length === 2)
    assert.equal(await page.locator('#chat .pending-message').count(), 1, 'a Tether prompt with your words keeps your send pending')
    state.messages = [...state.messages, user(11, words)]
    await settle(page, () => document.querySelector('#chat .pending-message') === null)
    assert.equal(await userText('Pasted by hand').count(), 1, 'your own echo confirms the send')

    // B1657: when the result of a send is not known, the page checks the chat. The draft stays until the message shows.
    const says = text => settle(page, text => document.querySelector('#notice').textContent === text, text)
    const box = page.locator('#message')
    for (const [send, width] of [['unconfirmed', 320], ['lost', 1280]]) {
      Object.assign(state, { send, posts: 0, busy: true, messages: [user(1, 'Go on.')], queued: [{ text: 'Go on.', time: null }] })
      await page.setViewportSize({ width, height: 900 })
      await page.goto(`${origin}/mobile/chat/?session=%2521`)
      await settle(page, () => document.getElementById('working')?.hidden === false)
      await box.fill('Go on.')
      await page.locator('#send').click()
      await says('Checking delivery…')
      if (shots) await page.screenshot({ path: path.join(shots, `legacy-checking-${width}.png`) })
      // The equal prompt from before moves from the queue into the chat: it is not this send. A second tap sends nothing.
      Object.assign(state, { messages: [...state.messages, user(20, 'Go on.')], queued: [] })
      await settle(page, () => document.querySelectorAll('#chat article.message.user').length === 2)
      await page.locator('#send').click()
      assert.equal(await box.inputValue(), 'Go on.', `${send}: the draft stays during the check`)
      state.messages = [...state.messages, user(21, 'Go on.')]
      await settle(page, () => document.querySelector('#message').value === '')
      assert.equal(await page.locator('#notice').textContent(), 'Delivered.')
      assert.equal(state.posts, 1, `${send}: one post`)
      // The agent stops and the chat never shows the next one.
      state.busy = false
      await box.fill('Never arrives.')
      await page.locator('#send').click()
      await says('Checking delivery…')
      await page.waitForFunction(() => document.querySelector('#notice').textContent === 'Delivery unknown. Check the chat before you send it again.', null, { timeout: 20000 })
      if (shots) await page.screenshot({ path: path.join(shots, `legacy-unknown-${width}.png`) })
      assert.equal(await box.inputValue(), 'Never arrives.', `${send}: the draft stays`)
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `${width} px: no side scroll`)
    }
    // The first message of a new conversation: the thread id arrives with it.
    Object.assign(state, { send: 'unconfirmed', posts: 0, busy: true, messages: [], thread: null })
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    await settle(page, () => document.getElementById('working')?.hidden === false)
    await box.fill('First message.')
    await page.locator('#send').click()
    await says('Checking delivery…')
    Object.assign(state, { thread: 'new-thread' })
    await page.waitForTimeout(2500)
    assert.equal(await box.inputValue(), 'First message.', 'The draft follows the new thread')
    assert.equal(await page.locator('#notice').textContent(), 'Checking delivery…')
    state.messages = [user(1, 'First message.')]
    await settle(page, () => document.querySelector('#message').value === '')
    assert.equal(state.posts, 1)
    delete state.thread
    Object.assign(state, { send: undefined, busy: false, queued: undefined })
    await page.setViewportSize({ width: 320, height: 900 })

    // 3. The working indicator and Stop follow the latest prompt, also when Tether sent it.
    state.messages = [user(1, 'Please fix the login page.'), user(12, 'A status update.', { source: 'tether', prompt: 'status' })]
    state.busy = true
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    await settle(page, () => document.getElementById('working')?.hidden === false)   // #working attaches on the first chat render
    assert.match(await page.evaluate(() => document.getElementById('working').previousElementSibling.textContent), /Tether status update/,
      'the working row sits under the newest prompt, a Tether row')
    // A folded Tether prompt whose text renders HTML with row classes never pulls Stop inside its closed disclosure.
    for (const example of ['message user', 'message tether-sent']) {
      state.messages = [user(1, 'Please fix the login page.'),
        user(13, `Review: an example.\n\n<div class="${example}">example row</div>`, { source: 'tether', prompt: 'review' })]
      await page.goto(`${origin}/mobile/chat/?session=%2521`)
      await settle(page, () => document.getElementById('working')?.hidden === false)   // #working attaches on the first chat render
      const place = await page.evaluate(() => { const node = document.getElementById('working'); return { row: node.parentElement.id, after: node.previousElementSibling?.textContent } })
      assert.equal(place.row, 'chat', `"${example}" in a message: the working row stays a chat row`)
      assert.match(place.after, /Review message from Tether/, `"${example}" in a message: the working row sits under that prompt`)
      assert.ok(await page.locator('#working button').isVisible(), `"${example}" in a message: Stop stays visible`)
    }
    state.busy = false
    await checkMixedBridges(page, errors)
    await page.setViewportSize({ width: 320, height: 900 })
    for (const [kind, choice, label, expected] of [
      ['permission', 'deny', 'Deny', 'Deny sent. Tell Claude what to do instead.'],
      ['plan', 'revise', 'Keep planning', 'Sent. Tell Claude what to change in the plan.'],
    ]) {
      const askBridge = { id: kind, nonce: 'fixture-' + kind, agent: null, kind, plan: 'Write a plan.',
        detail: { title: 'Run a command', command: 'printf fixture' }, choices: [{ id: choice, label, tone: 'default' }] }
      state.attention = { id: kind, reason: 'prompt', askBridge }
      await page.goto(`${origin}/mobile/chat/?session=%2521`)
      const message = page.locator('#message')
      await message.fill('Existing draft.')
      const card = page.locator('#hook-card')
      const button = card.getByRole('button', { name: label, exact: true })
      if (kind === 'permission') {
        state.holdConflict = true
        await button.click()
        const alert = card.getByRole('alert').filter({ hasText: applying })
        await alert.waitFor()
        assert.equal(await alert.textContent(), applying)
        assert.equal(await button.isEnabled(), true)
        assert.equal(await message.inputValue(), 'Existing draft.')
      }
      await button.click()
      await settle(page, expected => document.querySelector('#notice')?.textContent === expected, expected)
      await settle(page, () => document.activeElement?.id === 'message')
      assert.equal(await message.inputValue(), 'Existing draft.')
      assert.equal(await page.locator('#hook-card').isVisible(), false)
      assert.equal(answers.at(-1).choice, choice)
      const revision = 'a'.repeat(64)
      state.holdEpoch = 'legacy:' + kind
      state.attention = { id: 'screen-' + kind, reason: 'menu', question: 'Which color?', text: 'Which color?',
        menu_verified: revision, options: [{ id: 1, text: 'Blue' }, { id: 2, text: 'Red' }] }
      const answer = page.locator('#attention-card').getByRole('button', { name: '1 Blue' })
      await answer.waitFor()
      assert.equal(await page.locator('#notice').textContent(), '')
      const posted = page.waitForRequest(request => request.url().endsWith('/mobile/api/menu'))
      await answer.click()
      const write = (await posted).postDataJSON()
      assert.deepEqual(write, { session: pane.id, thread: pane.thread, holdEpoch: state.holdEpoch,
        choice: 1, label: 'Blue', revision })
    }
    await testAsks(page, answers)
    await testAnswerRules(page)
    assert.deepEqual(errors, [])
    console.log('Legacy chat: Tether prompts fold to labeled rows (also when the receipt binds late, and for inherited-name kinds); your own and pasted prompts stay user bubbles at 320, 360 and 1280 px; a Tether echo never confirms your send; the working row follows the newest prompt.')
  } finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
