// All prompt responses in these scenes are browser fixtures. Nothing reaches a terminal or a hook.
const assert = require('node:assert/strict')
const { prefsStore } = require('../browser_test_helper.cjs')
const askEvent = require('../../server/fixtures/claude_2.1.332_permission_request/ask-single.json')
const permissionEvent = require('../../server/fixtures/claude_2.1.332_permission_request/subagent-bash.json')
const planEvent = require('../../server/fixtures/claude_2.1.332_permission_request/plan.json')

const choice = (id, label, tone = 'default') => ({ id, label, tone })
const questions = askEvent.tool_input.questions
const [rule] = permissionEvent.permission_suggestions[0].rules
const ask = {
  kind: 'ask', tool: askEvent.tool_name, questions,
  choices: [choice('answer', 'Send answers', 'primary'), choice('deny', 'Chat about this'), choice('handoff', 'Answer in the terminal')],
}
const permission = {
  kind: 'permission', tool: permissionEvent.tool_name, waiting: 2, agent: { type: permissionEvent.agent_type },
  detail: { title: 'Bash', ...permissionEvent.tool_input, truncated: false,
    flags: [{ text: 'Runs outside the sandbox.', tone: 'danger' }] },
  choices: [choice('allow', 'Allow once', 'primary'),
    choice('allow:0', `Allow, and don't ask again for ${rule.toolName}(${rule.ruleContent}) in this project, also outside the sandbox`),
    choice('deny', 'Deny', 'danger')],
}
const plan = {
  kind: 'plan', tool: planEvent.tool_name, plan: planEvent.tool_input.plan,
  choices: [choice('approve:auto', 'Approve · auto mode', 'primary'), choice('approve:default', 'Approve · ask before edits'),
    choice('approve:acceptEdits', 'Approve · accept edits'), choice('revise', 'Keep planning')],
}
const prompts = {
  ask: 'Claude has questions for you.',
  permission: 'Claude needs your permission: Bash.',
  plan: 'Claude has a plan for you to review.',
}
const main = { ...permission, waiting: 1, agent: null, detail: { ...permission.detail, flags: [] } }
const subagent = { ...permission, detail: { ...permission.detail, flags: [] } }
const denyNotice = 'Deny sent. Tell Claude what to do instead.'
const reviseNotice = 'Sent. Tell Claude what to change in the plan.'

const screenQuestion = (epoch, text = 'Which color?') => ({
  holdEpoch: epoch, state: 'Input needed', approval: null,
  attention: { id: `screen:${epoch}`, reason: 'menu', text, question: text, menu_verified: 'a'.repeat(64),
    options: [{ id: 1, text: 'Blue' }, { id: 2, text: 'Type something.', free: true }] },
})

function surface(prompt, check, status = 200, screenReply = false, terminalOnly = false) {
  const states = new WeakMap()
  const card = `.bridge-dock[data-bridge-kind="${prompt.kind}"]`
  return {
    about: prompts[prompt.kind],
    landmark: terminalOnly ? '.ask-bar' : `${card} .bridge-head`,
    expect: terminalOnly ? {} : { 'ask-answer': status, ...(screenReply && { menu: 200 }) },
    async prepare(page, ctx) {
      // Each width and surface gets a private draft store, just like a new fixture conversation.
      const prefs = prefsStore()
      await page.route('**/mobile/api/prefs', route => route.fulfill({
        json: route.request().method() === 'GET' ? prefs.get() : prefs.post(route.request().postDataJSON()),
      }))
      let serial = 0
      let active, fallback
      const posts = [], menus = []
      const next = () => {
        serial++
        fallback = null
        active = { id: `request-${serial}`, nonce: `fixture-nonce-${serial}`, waiting: 1, agent: null, ...prompt }
      }
      next()
      let release
      // Hold the denial until the page shows the in-flight state.
      const blocked = status === 409 ? new Promise(resolve => { release = resolve }) : null
      states.set(page, { posts, menus, next, release, showScreen: epoch => { fallback = screenQuestion(epoch) } })
      if (prompt.kind === 'plan') {
        await page.route('**/mobile/api/file-check', route => route.fulfill({ json: { results: {} } }))
      }
      await page.route('**/terminal/live/**', route => route.fulfill({
        contentType: 'text/html', body: '<!doctype html><title>Fixture terminal</title>',
      }))
      await page.route('**/mobile/api/chat?**', async route => {
        if (new URL(route.request().url()).searchParams.get('session') !== ctx.pane) return route.fallback()
        await route.fulfill({ json: {
          agent: 'claude', state: active ? 'Input needed' : 'Idle', session: ctx.pane, thread: ctx.thread, writable: true,
          messages: [{ role: 'user', text: 'Please work through the change.' }], busy: false, earlier: 0, limit: 100,
          // An old parsed approval can be present in a status update. The bridge must take priority.
          approval: active && prompt.kind === 'ask' ? { id: 'old-screen', actionable: true, text: 'Old approval',
            options: [{ id: 1, text: 'Old screen choice' }] } : null,
          attention: active ? { id: active.id, reason: 'prompt', text: prompts[prompt.kind], askBridge: active } : null,
          ...(fallback ?? {}),
        } })
      })
      if (screenReply) await page.route('**/mobile/api/menu', route => {
        menus.push(route.request().postDataJSON())
        fallback = null
        return route.fulfill({ json: { accepted: true } })
      })
      await page.route('**/mobile/api/ask-answer', async route => {
        const body = route.request().postDataJSON()
        posts.push(body)
        if (blocked) {
          await blocked
        } else if (body.choice === 'handoff' || body.choice === 'revise' || body.choice === 'deny' && !prompt.agent) {
          active = null
          if (body.choice !== 'handoff') fallback = { state: 'Working', approval: null, plan: null, attention: null }
        } else {
          next()
        }
        await route.fulfill({ status, json: status === 200
          ? { status: body.choice === 'handoff' ? 'handoff' : 'submitted' }
          : { error: 'stale fixture request' } })
      })
    },
    async open(page, ctx) {
      const section = page.locator(card)
      await section.waitFor()
      try {
        await page.getByRole('button', { name: 'Open terminal', exact: true }).click()
        const bar = page.locator('.ask-bar')
        await bar.getByText(prompts[prompt.kind], { exact: true }).waitFor()
        if (terminalOnly) return
        await bar.getByRole('button', { name: prompt.kind === 'ask' ? 'Answer in chat' : 'Review in chat' }).click()
        await section.waitFor()
        await check(page, section, states.get(page), ctx)
        await page.locator('.status-stack').evaluate(element => { element.scrollTop = 0 })
      } finally {
        states.get(page).release?.()
      }
    },
  }
}

async function posted(state, ctx, number, answer) {
  // The card takes focus before it sends the answer, so wait for the request itself, not for the focus.
  while (state.posts.at(-1)?.id !== `request-${number}`) await new Promise(resolve => setImmediate(resolve))
  const { requestId, ...body } = state.posts.at(-1)
  assert.ok(requestId)
  assert.deepEqual(body, { session: ctx.pane, thread: ctx.thread, id: `request-${number}`,
    nonce: `fixture-nonce-${number}`, ...answer })
}

async function watchMessages(page) {
  const posts = []
  await page.route('**/mobile/api/message', route => {
    posts.push(route.request().postDataJSON())
    return route.fulfill({ json: { accepted: true } })
  })
  return posts
}

async function focused(page, target) {
  await page.waitForFunction(selector => document.activeElement?.matches(selector), target).catch(async error => {
    const got = await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 120))
    throw new Error(`focus is not on ${target}, it is on ${got}`, { cause: error })
  })
}

async function noticeFits(page, text) {
  const notice = page.getByRole('status').filter({ hasText: text })
  await notice.waitFor()
  assert.equal(await notice.locator('.notice-text').evaluate(node => node.scrollWidth <= node.clientWidth + 1), true)
}

const helperStates = new WeakMap()

module.exports = {
  'bridge-terminal-bar': surface(main, undefined, 200, false, true),
  'bridge-terminal-bar-ask': surface(ask, undefined, 200, false, true),
  'bridge-terminal-bar-plan': surface(plan, undefined, 200, false, true),
  'bridge-quick-reply': {
    about: 'Deny a permission from a pinned chat and focus that chat’s Quick Reply',
    landmark: '.side-pin-quick .bridge-head',
    expect: { 'ask-answer': 200, menu: 200 },
    async open(page, ctx) {
      const pin = { id: ctx.pane, thread: ctx.thread, label: 'Pinned fixture', tmux_session: '$1',
        agent: 'claude', writable: true, state: 'Input needed' }
      const prefs = prefsStore({ prefs: { sidePins: [{ pane: pin.id }],
        drafts: { [JSON.stringify([pin.id, pin.thread])]: { text: 'Existing draft.', at: Date.now() / 1000 } } } })
      let serial = 1
      let active = main, fallback = null
      const posts = [], menus = [], messages = await watchMessages(page)
      const scope = { ...pin, session: pin.id, messages: [{ id: '1', role: 'user', text: 'Please work through the change.' }],
        busy: false, earlier: 0, approval: null }
      await page.route('**/mobile/api/prefs', route => route.fulfill({
        json: route.request().method() === 'GET' ? prefs.get() : prefs.post(route.request().postDataJSON()),
      }))
      await page.route('**/mobile/api/sessions*', route => route.fulfill({ json: { sessions: [pin], default_thread: pin.thread } }))
      await page.route('**/mobile/api/file-check', route => route.fulfill({ json: { results: {} } }))
      await page.route('**/mobile/api/chat?**', route => {
        const id = `request-${serial}`
        return route.fulfill({ json: { ...scope, ...(active
          ? { attention: { id, reason: 'prompt', text: prompts[active.kind],
            askBridge: { ...active, id, nonce: `fixture-nonce-${serial}` } } }
          : fallback ?? { attention: null, state: 'Idle' }) } })
      })
      await page.route('**/mobile/api/ask-answer', route => {
        posts.push(route.request().postDataJSON())
        serial++
        active = null
        return route.fulfill({ json: { status: 'submitted' } })
      })
      await page.route('**/mobile/api/menu', route => {
        menus.push(route.request().postDataJSON())
        fallback = null
        return route.fulfill({ json: { accepted: true } })
      })
      await page.reload()
      await page.locator('.side-pin-bubble, .pins-status-chip').click()
      const quick = page.locator('.side-pin-quick')
      const card = quick.locator('.bridge-dock')
      const reply = quick.locator('textarea')
      for (const [request, action, label, notice, answer] of [
        [main, 'deny', 'Deny', denyNotice, 'Teal'],
        [plan, 'revise', 'Keep planning', reviseNotice, 'Purple'],
      ]) {
        active = request
        const at = serial
        assert.equal(await card.locator('.bridge-feedback').count(), 0)
        await card.getByRole('button', { name: label, exact: true }).press('Enter')
        await quick.getByRole('status').getByText(notice).waitFor()
        await focused(page, '.side-pin-quick textarea')
        assert.equal(await page.locator('.composer textarea').inputValue(), 'Existing draft.')
        await posted({ posts }, ctx, at, { choice: action })

        await reply.fill(answer)
        const holdEpoch = `fixture:${serial}`
        fallback = screenQuestion(holdEpoch)
        await quick.getByText('Which color?', { exact: true }).waitFor()
        await quick.getByRole('status').getByText(notice).waitFor({ state: 'hidden' })
        assert.equal(await reply.inputValue(), answer)
        await quick.getByRole('button', { name: 'Send', exact: true }).click()
        await quick.waitFor({ state: 'hidden' })
        assert.deepEqual(menus.at(-1), {
          session: ctx.pane, thread: ctx.thread, holdEpoch, choice: 2, answer, revision: 'a'.repeat(64),
        })
        active = main
        await page.locator('.side-pin-action').click()
      }
      assert.deepEqual(messages, [])
      await page.reload()
      await page.locator('.side-pin-bubble, .pins-status-chip').click()
      await card.getByRole('button', { name: 'Allow once', exact: true }).waitFor()
      await page.locator('.side-pin-list').evaluate(list => { list.scrollTop = 0 })
    },
  },
  'bridge-helpers': {
    about: 'Open bridge requests in a chat’s helpers',
    landmark: '.task-answers .task-question:has-text("Claude has a plan for you to review.")',
    expect: { 'ask-answer': 200, 'task-tree/answer': 200 },
    async prepare(page, ctx) {
      helperStates.set(page, { writes: [] })
      const state = helperStates.get(page)
      const pane = { id: ctx.pane, thread: ctx.thread, label: 'Fixture chat', tmux_session: '$1',
        agent: 'claude', writable: true, state: 'Idle' }
      const helpers = [plan, permission, ask].map((prompt, at) => {
        const id = `helper-request-${at}`
        return { ...pane, id: `%${900 + at}`, thread: `helper-${at}`, task: pane.id,
          pane_name: `${prompt.kind[0].toUpperCase()}${prompt.kind.slice(1)} helper`, state: 'Input needed',
          attention: { id, reason: 'prompt', text: prompts[prompt.kind],
            askBridge: { id, nonce: id, waiting: 1, agent: null, ...prompt } } }
      })
      state.helpers = helpers
      await page.route('**/mobile/api/sessions*', route => route.fulfill({
        json: { sessions: [pane, ...helpers], default_thread: ctx.thread, groups: {} },
      }))
      // Neighboring chat and footer prefetches must use these same synthetic helpers.
      const helperFor = route => helpers.find(helper =>
        helper.id === new URL(route.request().url()).searchParams.get('session'))
      await page.route('**/mobile/api/chat?**', route => {
        const helper = helperFor(route)
        return helper ? route.fulfill({ json: { ...helper, session: helper.id, messages: [],
          busy: false, earlier: 0, limit: 100, approval: null } }) : route.fallback()
      })
      await page.route('**/mobile/api/footer?**', route =>
        helperFor(route) ? route.fulfill({ json: {} }) : route.fallback())
      await page.route('**/mobile/api/ask-answer', route => route.fulfill({ json: { status: 'submitted' } }))
      await page.route('**/mobile/api/task-tree/answer', route => {
        state.writes.push(route.request().postDataJSON())
        return route.fulfill({ json: { ok: true } })
      })
    },
    async open(page) {
      const tasks = page.locator('.task-answers')
      for (const text of Object.values(prompts)) await tasks.getByText(text, { exact: false }).waitFor()
      assert.equal(await tasks.getByRole('button', { name: 'Open Plan helper', exact: true }).count(), 1)
      assert.equal(await tasks.getByRole('button', { name: 'Open Permission helper', exact: true }).count(), 1)
      const post = page.waitForRequest(request => request.url().endsWith('/mobile/api/ask-answer'))
      await tasks.getByRole('button', { name: 'Blue', exact: true }).press('Enter')
      const { requestId, ...body } = (await post).postDataJSON()
      assert.ok(requestId)
      assert.deepEqual(body, { session: '%902', thread: 'helper-2', id: 'helper-request-2', nonce: 'helper-request-2',
        choice: 'answer', answers: { [questions[0].question]: 'Blue' } })
      const sent = tasks.getByText('Sent to Ask helper.', { exact: true })
      await sent.waitFor()
      const state = helperStates.get(page)
      const native = state.helpers[2]
      state.helpers[2] = { ...native, ...screenQuestion('helper:3', 'Which shade?'), answer_digest: 'b'.repeat(64) }
      await tasks.getByText('Which shade?', { exact: false }).waitFor()
      await sent.waitFor({ state: 'hidden' })
      await tasks.getByRole('button', { name: 'Blue', exact: true }).press('Enter')
      await sent.waitFor()
      assert.deepEqual(state.writes, [{ pane: '%902', thread: 'helper-2', holdEpoch: 'helper:3',
        digest: 'b'.repeat(64), choice: 1 }])
      state.helpers[2] = { ...native, attention: { ...native.attention,
        askBridge: { ...native.attention.askBridge, nonce: 'helper-next' } } }
      await tasks.getByText(prompts.ask, { exact: false }).waitFor()
      await tasks.evaluate(element => { element.scrollTop = 0 })
    },
  },
  'bridge-ask': surface(ask, async (page, card, state, ctx) => {
    assert.equal(await page.getByRole('button', { name: 'Old screen choice' }).count(), 0)
    const submit = card.getByRole('button', { name: 'Send answer', exact: true })
    assert.equal(await submit.isEnabled(), false)
    await card.getByRole('radio', { name: /Blue/ }).press('Space')
    await submit.press('Enter')
    await focused(page, '.bridge-dock')
    await card.getByRole('radio', { name: /Blue/ }).waitFor()
    await page.waitForFunction(() => !document.querySelector('.ask-form-option input:checked'))
    // The next request has replaced the answered one: the card keeps the keyboard.
    await focused(page, '.bridge-dock')
    await posted(state, ctx, 1, { choice: 'answer', answers: { [questions[0].question]: 'Blue' } })

    await card.getByRole('button', { name: 'Chat about this' }).press('Enter')
    await focused(page, '.composer textarea')
    await posted(state, ctx, 2, { choice: 'deny' })
    state.next()
    await card.waitFor()
    await card.getByRole('button', { name: 'Answer in the terminal', exact: true }).press('Enter')
    await card.waitFor({ state: 'hidden' })
    await posted(state, ctx, 3, { choice: 'handoff' })
    state.next()
    await card.waitFor()
  }),
  'bridge-permission': surface(main, async (page, card, state, ctx) => {
    const messages = await watchMessages(page)
    const composer = page.locator('.composer textarea')
    await composer.fill('Existing draft.')
    assert.equal(await card.locator('.bridge-feedback').count(), 0)
    await card.getByRole('button', { name: 'Deny', exact: true }).press('Enter')
    await card.waitFor({ state: 'hidden' })
    await noticeFits(page, denyNotice)
    await focused(page, '.composer textarea')
    assert.equal(await composer.inputValue(), 'Existing draft.')
    assert.deepEqual(messages, [])
    await posted(state, ctx, 1, { choice: 'deny' })
    state.showScreen('chat:4')
    await page.getByText('Which color?', { exact: true }).waitFor()
    await page.getByText(denyNotice, { exact: true }).waitFor({ state: 'hidden' })
    await page.locator('.composer').getByRole('button', { name: 'Send message', exact: true }).click()
    await page.waitForFunction(() => !document.querySelector('.composer textarea')?.value)
    assert.deepEqual(state.menus, [{ session: ctx.pane, thread: ctx.thread, holdEpoch: 'chat:4',
      choice: 2, answer: 'Existing draft.', revision: 'a'.repeat(64) }])
    assert.deepEqual(messages, [])
    state.next()
    await card.waitFor()
  }, 200, true),
  'bridge-permission-subagent': surface(subagent, async (page, card, state, ctx) => {
    const messages = await watchMessages(page)
    await card.getByText('1 of 2 requests', { exact: true }).waitFor()
    await card.getByLabel('Tell the agent why (optional)', { exact: true }).fill('Run the read-only check.')
    await card.getByRole('button', { name: 'Deny and send', exact: true }).press('Enter')
    await focused(page, '.bridge-dock')
    await posted(state, ctx, 1, { choice: 'deny', message: 'Run the read-only check.' })
    assert.deepEqual(messages, [])
    await page.waitForFunction(() => document.querySelector('.bridge-feedback input')?.value === '')
    await focused(page, '.bridge-dock')
  }),
  'bridge-permission-unsandboxed': surface({ ...main, detail: permission.detail }, async (page, card, state, ctx) => {
    const sandbox = card.getByText('Runs outside the sandbox.', { exact: true })
    await sandbox.waitFor()
    assert.equal(await sandbox.evaluate(el => el.classList.contains('danger-text')), true)
    assert.equal(await sandbox.evaluate(el => !!(el.compareDocumentPosition(
      el.closest('section').querySelector('[aria-label="Command"]')) & Node.DOCUMENT_POSITION_FOLLOWING)), true)
    assert.equal(await card.getByLabel('Command', { exact: true }).textContent(), permission.detail.command)
    await card.getByRole('button', { name: /, also outside the sandbox$/ }).waitFor()
    await card.getByRole('button', { name: 'Allow once', exact: true }).press('Enter')
    await card.getByRole('button', { name: 'Sending…', exact: true }).waitFor()
    assert.equal(await card.locator('button:enabled').count(), 0)
    state.release()
    await card.getByRole('alert').getByText('This request is no longer waiting.').waitFor()
    assert.equal(await page.getByRole('status').filter({ hasText: /(?:allowed|denied|approved|sent)\./i }).count(), 0)
    await posted(state, ctx, 1, { choice: 'allow' })
    state.next()
    await card.getByRole('alert').waitFor({ state: 'hidden' })
  }, 409),
  'bridge-plan': surface(plan, async (page, card, state, ctx) => {
    const messages = await watchMessages(page)
    const composer = page.locator('.composer textarea')
    await composer.fill('Existing plan draft.')
    await card.getByLabel('Plan', { exact: true }).waitFor()
    assert.equal(await card.locator('.plan-feedback').count(), 0)
    await card.getByRole('button', { name: 'Keep planning', exact: true }).press('Enter')
    await card.waitFor({ state: 'hidden' })
    await noticeFits(page, reviseNotice)
    await focused(page, '.composer textarea')
    assert.equal(await composer.inputValue(), 'Existing plan draft.')
    assert.deepEqual(messages, [])
    await posted(state, ctx, 1, { choice: 'revise' })
    state.next()
    await card.getByRole('button', { name: 'Approve · ask before edits', exact: true }).press('Enter')
    await focused(page, '.bridge-dock')
    await posted(state, ctx, 2, { choice: 'approve:default' })
    await card.getByRole('button', { name: 'Approve · ask before edits', exact: true }).waitFor()
  }),
}
