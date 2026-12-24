// Run from ui/: node test_legacy_menu_card.cjs. The legacy chat (/mobile/chat/, server/index.html + server/app.js).
// A card answer names the question it answers: it posts /menu with the verified revision, never a bare /key digit.
// An unverified question, or a multi-select question, shows no card and no raw keys: only Open terminal.
const { strict: assert } = require('node:assert')
const fs = require('node:fs/promises')
const path = require('node:path')
const { execFileSync } = require('node:child_process')
const { getBrowser } = require('./browser_test_helper.cjs')

const server = path.resolve(__dirname, '../server')
const origin = 'http://127.0.0.1:9877'
const question = 'Which screenshot format should the report use?'
const revision = 'c'.repeat(64)
const options = [{ id: 1, text: 'PNG', selected: true }, { id: 2, text: 'WebP' }, { id: 3, text: 'Type something.', free: true }]
const pane = { id: '%21', tmux_session: '$1', label: 'Legacy', dir: '/fixture', agent: 'claude', state: 'Input needed',
  writable: true, thread: 'legacy-thread', holdEpoch: 'fixture-epoch', approval: null }
const target = { session: pane.id, thread: pane.thread, holdEpoch: pane.holdEpoch }
const multi = { index: 0, total: 1, header: 'Features', multi: true, question, options, tabs: [], keys: [] }
const cases = [
  { name: 'verified', attention: { menu_verified: revision, screenPrompt: 'legacy-menu-screen', screenKeys: ['Escape'] }, card: true },
  { name: 'unverified', attention: { menu_verified: false }, card: false },
  { name: 'multi-select', attention: { menu_verified: revision, ask_current: multi }, card: false },
]

const attentionFor = current => ({ id: 'legacy-menu', reason: 'menu', text: `${question}\n❯ 1. PNG\n  2. WebP\n  3. Type something.`,
  question, options, ...current.attention })

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    const page = await browser.contexts()[0].newPage()
    page.setDefaultTimeout(4000)
    const errors = [], writes = []
    let current, approval = null, agentName = pane.agent, rejectKey = false, busy = false
    const changedPrompt = 'Claude Code 2.1.337 changed the terminal prompt.'
    page.on('pageerror', error => errors.push(error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (request.method() !== 'GET') {
          writes.push({ endpoint, body: request.postDataJSON() })
          if (endpoint === 'key' && rejectKey) return route.fulfill({ status: 409, json: { error: changedPrompt } })
          return route.fulfill({ json: { accepted: true } })
        }
        const shown = { ...pane, agent: agentName, approval,
          attention: !approval && current ? attentionFor(current) : null }
        if (endpoint === 'sessions') return route.fulfill({ json: { sessions: [shown], default_thread: pane.thread } })
        if (endpoint === 'chat') return route.fulfill({ json: { ...shown, session: pane.id, messages: [], busy, earlier: 0 } })
        return route.fulfill({ json: {} })
      }
      if (url.pathname === '/mobile/chat/') return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(server, 'index.html')) })
      if (url.pathname === '/mobile/app.js') return route.fulfill({ contentType: 'text/javascript', body: await fs.readFile(path.join(server, 'app.js')) })
      if (url.pathname.startsWith('/mobile/vendor/')) {
        return route.fulfill({ contentType: 'text/javascript', body: await fs.readFile(path.join(server, 'vendor', path.basename(url.pathname))) })
      }
      return route.fulfill({ status: 204, body: '' })
    })

    for (const width of [320, 1280]) {
      await page.setViewportSize({ width, height: 800 })
      for (current of cases) {
        writes.length = 0
        await page.goto(`${origin}/mobile/chat/?session=%2521`)
        const panel = page.locator('#attention')
        await panel.waitFor()
        const card = page.locator('#attention-card')
        await page.waitForFunction(() => document.querySelector('#attention-text')?.textContent.includes('PNG'))
        assert.equal(await card.isVisible(), current.card, `${current.name} card at ${width} px`)
        if (current.card) {
          const buttons = card.locator('.opts button')
          assert.equal(await buttons.count(), 2, 'the free row is not a card answer')
          const posted = page.waitForRequest(request => request.method() === 'POST')
          await buttons.filter({ hasText: 'WebP' }).click()
          const request = await posted
          assert.equal(new URL(request.url()).pathname, '/mobile/api/menu')
          assert.deepEqual(request.postDataJSON(), { ...target, choice: 2, label: 'WebP', revision })
        } else {
          // No raw key on a question nobody verified: the interactive terminal instead.
          assert.equal(await page.locator('#attention-keys button:visible').count(), 0, `${current.name}: no raw keys`)
          assert.equal(await page.locator('#attention-type').isVisible(), false, `${current.name}: no typing`)
          const open = page.getByRole('button', { name: 'Open terminal', exact: true })
          await open.click()
          const frame = page.locator('#model-frame')
          await page.waitForFunction(() => document.querySelector('#model-frame')?.getAttribute('src')?.includes('/terminal/live/'))
          assert.equal(new URL(await frame.getAttribute('src'), origin).searchParams.get('arg'), 'z' + pane.id)
          assert.equal(await page.locator('#model-keys [data-key="Enter"]').isDisabled(), true)
          assert.equal(await page.getByRole('button', { name: 'Ctrl+C', exact: true }).isEnabled(), true)
          await page.locator('#close-model').click()
        }
        assert.equal(writes.filter(({ endpoint }) => ['key', 'type'].includes(endpoint)).length, 0)
      }
    }
    // One page, no reload: the controls follow each new attention value and do not keep the last state.
    const yesNo = { name: 'yes-no', attention: { id: 'legacy-yes-no', reason: 'permission', text: 'Allow the edit? (y/n)',
      question: undefined, options: [], menu_verified: false } }
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    await page.locator('#attention').waitFor()
    const visible = selector => page.locator(selector).isVisible()
    const post = async (endpoint, action) => {
      const [request] = await Promise.all([
        page.waitForRequest(request => request.method() === 'POST' && new URL(request.url()).pathname === '/mobile/api/' + endpoint),
        action(),
      ])
      return request.postDataJSON()
    }
    for (const [step, terminal, card, typing, keys] of [
      [cases[1], true, false, false, []],
      [cases[0], false, true, false, ['Escape']],
      [cases[2], true, false, false, []],
      [yesNo, true, false, false, []],
    ]) {
      current = step
      await page.evaluate(value => updateAttention(value), attentionFor(step))
      assert.equal(await visible('#attention-terminal'), terminal, `${step.name}: Open terminal`)
      assert.equal(await visible('#attention-card'), card, `${step.name}: card`)
      assert.equal(await visible('#attention-type'), typing, `${step.name}: typing`)
      assert.deepEqual(await page.locator('#attention-keys button:visible:enabled').evaluateAll(nodes => nodes.map(node => node.dataset.key)),
        keys, `${step.name}: keys`)
    }

    const permissions = { name: 'permissions', attention: { reason: 'permissions', text: 'Permissions',
      screenPrompt: 'legacy-permissions-screen', screenKeys: ['Down'] } }
    for (const width of [320, 1280]) {
      await page.setViewportSize({ width, height: 800 })
      current = permissions
      await page.goto(`${origin}/mobile/chat/?session=%2521`)
      const keys = page.locator('#attention-keys')
      const down = keys.getByRole('button', { name: 'Down', exact: true })
      const enter = keys.getByRole('button', { name: 'Enter', exact: true })
      await down.waitFor()
      assert.equal(await enter.isDisabled(), true)
      rejectKey = true
      assert.deepEqual(await post('key', () => down.press('Enter')), {
        ...target, key: 'Down', screenPrompt: permissions.attention.screenPrompt })
      await page.locator('#attention-error').filter({ hasText: changedPrompt }).waitFor()
      rejectKey = false

      // Interact opens the same pane and sends its current card binding with each enabled key.
      await page.evaluate(() => document.querySelector('#screen-dialog').showModal())
      await page.locator('#screen-interact').click()
      await page.waitForFunction(() => document.querySelector('#model-frame')?.getAttribute('src')?.includes('/terminal/live/'))
      assert.equal(new URL(await page.locator('#model-frame').getAttribute('src'), origin).searchParams.get('arg'), 'z' + pane.id)
      const toolbar = page.locator('#model-keys')
      assert.equal(await toolbar.getByRole('button', { name: 'Enter', exact: true }).isDisabled(), true)
      assert.deepEqual(await post('key', () => toolbar.getByRole('button', { name: 'Down', exact: true }).click()), {
        ...target, key: 'Down', screenPrompt: permissions.attention.screenPrompt })
      const copy = toolbar.getByRole('button', { name: 'Ctrl+C', exact: true })
      assert.deepEqual(await post('key', () => copy.click()), { ...target, key: 'C-c' })
      current = cases[0]
      await page.evaluate(() => refresh())
      const escape = toolbar.locator('[data-key="Escape"]:enabled')
      await escape.waitFor()
      assert.equal(await toolbar.getByRole('button', { name: 'Down', exact: true }).isDisabled(), true)
      assert.deepEqual(await post('key', () => escape.click()), {
        ...target, key: 'Escape', screenPrompt: current.attention.screenPrompt, escape: 'key' })
      assert.equal(await toolbar.evaluate(node => node.scrollWidth <= innerWidth), true)
      await page.locator('#close-model').click()
    }

    const login = { url: 'https://example.invalid/sign-in', code: true }
    current = { name: 'sign-in', attention: { reason: 'login', text: 'Paste code here', login } }
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    await page.locator('#attention-input').fill('fixture-code')
    assert.deepEqual(await post('type', () => page.getByRole('button', { name: 'Type + Enter', exact: true }).click()), {
      ...target, text: 'fixture-code', enter: true, login_url: login.url })

    current = null
    busy = true
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    assert.deepEqual(await post('key', () => page.getByRole('button', { name: 'Stop', exact: true }).click()), {
      ...target, key: 'Escape', stop: true })
    busy = false

    agentName = 'codex'
    current = yesNo
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    assert.deepEqual(await post('key', () => page.locator('#attention-keys [data-key="y"]').click()), { ...target, key: 'y' })
    agentName = 'claude'
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    await page.locator('#attention').waitFor()

    // A poll of the same request keeps the choice. A new request ID clears it, also with the same text, so a choice
    // made for one request never answers the next one (B1363).
    const update = async value => {
      approval = value
      await page.evaluate(value => updateApproval(value), approval)
    }
    await update({ id: 'instance-1', text_id: 'text-1', text: 'Bash command\n  git status --short\nDo you want to proceed?', actionable: true,
      options: [{ id: 1, text: 'Yes' }, { id: 2, text: 'No' }] })
    const no = page.locator('#approval').getByRole('radio', { name: '2. No' })
    const submit = page.locator('#approval-submit')
    await no.check()
    await update({ ...approval })
    assert.equal(await no.isChecked(), true, 'the next poll of the same request keeps the choice')
    await update({ ...approval, id: 'instance-2' })
    assert.equal(await no.isChecked(), false, 'a new request with the same text clears the choice')
    assert.equal(await submit.isDisabled(), true)
    await no.check()
    const [approved] = await Promise.all([
      page.waitForRequest(request => request.method() === 'POST' && new URL(request.url()).pathname === '/mobile/api/approval'),
      submit.click(),
    ])
    assert.deepEqual(approved.postDataJSON(), { ...target, approval: 'instance-2', choice: 2 })
    await page.locator('#approval-submit:enabled').waitFor()
    assert.equal(await no.isChecked(), true)
    await update({ ...approval, id: 'instance-3', text_id: 'text-2', text: 'Bash command\n  git diff --stat\nDo you want to proceed?' })
    assert.equal(await no.isChecked(), false, 'different approval text clears the choice')
    assert.equal(await submit.isDisabled(), true)
    console.log('Legacy approval card: the same request keeps the selection; a new request clears it and posts its own ID.')

    // B1360 r1 #4: agy draws the same MCP chooser for each call of a tool. Cards from the server code: a choice made on
    // the first call stays through the next poll of that call, and the next call starts with no choice.
    const [first, again, second] = JSON.parse(execFileSync('python3', ['-c',
      'import test_agy_mcp_approval as t; t.print_two_call_cards()'], { cwd: server, encoding: 'utf8' }))
    assert.equal(first.text, second.text, 'the two calls draw the same card text')
    await update(first)
    const deny = page.locator('#approval').getByRole('radio', { name: /^4\. / })
    await deny.check()
    await update(again)
    assert.equal(await deny.isChecked(), true, 'the next poll of the same call keeps the choice')
    await update(second)
    assert.equal(await deny.isChecked(), false, 'the next call of the same tool starts with no choice')
    assert.equal(await submit.isDisabled(), true)
    console.log('Legacy MCP card: the next call of the same tool clears the choice; the next poll of one call keeps it.')

    // B1360 r3 #5: the server cuts the allowed answers from [1, 4] to [4] when Allow loses its proof. The radios follow
    // the server and the choice clears, even with the same ids (a page that kept Allow could post it).
    const allow = page.locator('#approval').getByRole('radio', { name: /^1\. / })
    const radioIds = async () => page.locator('#approval input[type="radio"]').evaluateAll(radios => radios.map(radio => radio.value))
    const both = { ...first, id: 'mcp-same', text_id: 'mcp-same-text', showWhole: true }
    await update(both)
    assert.deepEqual(await radioIds(), ['1', '4'])
    await allow.check()
    await update({ ...both, options: both.options.filter(option => option.id === 4), answers: { approve: null, reject: 4 } })
    assert.deepEqual(await radioIds(), ['4'], 'the radios are the allowed answers')
    assert.equal(await page.locator('#approval input[type="radio"]:checked').count(), 0, 'no choice is kept')
    assert.equal(await submit.isDisabled(), true)
    const [proved, lost] = JSON.parse(execFileSync('python3', ['-c',
      'import test_agy_mcp_approval as t; t.print_lost_proof_cards()'], { cwd: server, encoding: 'utf8' }))
    await update(proved)
    assert.deepEqual(await radioIds(), ['1', '4'])
    await allow.check()
    await update(lost)
    assert.deepEqual(await radioIds(), ['4'], 'the server card without the proof has Deny only')
    assert.equal(await page.locator('#approval input[type="radio"]:checked').count(), 0)
    assert.equal(await submit.isDisabled(), true)
    // A new instance of an agy chooser (showWhole) clears the choice even when its text_id stays the same.
    await update(both)
    await allow.check()
    await update({ ...both, id: 'mcp-same-2' })
    assert.equal(await allow.isChecked(), false, 'a new instance of the agy chooser starts with no choice')
    console.log('Legacy MCP card: [1, 4] then [4] rebuilds the radios and clears the choice; a new agy instance clears it too.')

    // B1415 r1 #3: agy draws the same command, file or trust chooser for the next question. Cards from the server code:
    // the next poll keeps the choice; the same card with a new id starts with no choice and new radios.
    const instances = JSON.parse(execFileSync('python3', ['-c',
      'import test_agy_chooser_keys as t; t.print_agy_instance_cards()'], { cwd: server, encoding: 'utf8' }))
    const shots = process.env.SHOTS
    if (shots) await fs.mkdir(shots, { recursive: true })
    const openTerminal = page.locator('#approval-terminal')
    const keyBar = () => page.evaluate(() => {
      openModelPicker(selected, thread); modelKeys.querySelector('[data-key="C-c"]').hidden = false; updateModelKeys()
    })
    for (const width of [320, 1280]) {
      await page.setViewportSize({ width, height: 800 })
      agentName = 'antigravity'
      approval = null
      await page.goto(`${origin}/mobile/chat/?session=%2521`)
      await page.locator('#attention').waitFor()
      for (const [name, [card, poll, next]] of Object.entries(instances)) {
        assert.equal(card.text_id, next.text_id, `${name}: the same question text`)
        assert.notEqual(card.id, next.id, `${name}: a new instance`)
        await update(card)
        assert.equal(await openTerminal.isVisible(), true, `${name}: a card with no screen keys offers the terminal at ${width} px`)
        assert.equal(await openTerminal.evaluate(node => node.getBoundingClientRect().right <= innerWidth), true)
        if (shots) await page.screenshot({ path: path.join(shots, `legacy-agy-${name}-${width}.png`) })
        const last = page.locator('#approval input[type="radio"]').last()
        await last.check()
        const radio = await last.elementHandle()
        await update(poll)
        assert.equal(await last.isChecked(), true, `${name}: the next poll keeps the choice`)
        await update(next)
        assert.equal(await page.locator('#approval input[type="radio"]:checked').count(), 0, `${name}: a new instance clears the choice`)
        assert.equal(await radio.evaluate(node => node.isConnected), false, `${name}: the radios are rebuilt`)
        assert.equal(await submit.isDisabled(), true)
      }

      // B1415 r1 #5: no raw key from the live terminal's key bar on an agy card with no screen keys, Ctrl+C included.
      await update(instances.command[0])
      await keyBar()
      for (const key of ['Up', 'Down', 'Left', 'Right', 'Enter', 'Escape', 'C-c']) {
        assert.equal(await page.locator(`#model-keys [data-key="${key}"]`).isDisabled(), true, `${key} is off on an agy chooser at ${width} px`)
      }
      if (shots) await page.screenshot({ path: path.join(shots, `legacy-agy-key-bar-${width}.png`) })
      approval = null
      await page.evaluate(() => { updateApproval(null); updateModelKeys() })
      assert.equal(await page.locator('#model-keys [data-key="Escape"]').isDisabled(), false, 'with no card the keys work again')
      await page.evaluate(() => document.querySelector('#model-dialog').close())

      // B1415 r2 #3: the refusal is for agy cards only. A trust card the server cannot read on a Claude tab also has
      // screenKeys []; its key bar keeps Ctrl+C (the legacy bar shows Ctrl+C on Claude tabs only).
      agentName = 'claude'
      await page.goto(`${origin}/mobile/chat/?session=%2521`)
      await page.locator('#attention').waitFor()
      await update({ id: null, text: 'Tether cannot read this trust card.', actionable: false, screenKeys: [] })
      await keyBar()
      const copy = page.locator('#model-keys [data-key="C-c"]')
      assert.equal(await copy.isDisabled(), false, `Ctrl+C works on a Claude card with no screen keys at ${width} px`)
      assert.deepEqual(await post('key', () => copy.click()), { ...target, key: 'C-c' })
      approval = null
      await page.evaluate(() => { updateApproval(null); document.querySelector('#model-dialog').close() })
    }
    console.log('Legacy agy cards (command, file, trust) at 320 and 1280 px: a new id clears the choice and rebuilds the radios; Open terminal shows; the key bar is off, Ctrl+C too; a Claude card with no keys keeps Ctrl+C.')
    assert.deepEqual(errors, [])
    console.log('Legacy card: revision-bound menu, screen-bound Down, disabled Enter, 409 text, and free Ctrl+C at 320 px and 1280 px. Sign-in, Stop and Codex retain their request contracts.')
  } finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
