// The backlog page, its search and filters, the ⌥B keys, and backlog results in search (⌥Space), against an existing build.
// Every API request stays in this page's fixtures. Run: pnpm exec vite build --outDir <dir>, then DIST=<dir> node test_backlog_ui.cjs
const assert = require('node:assert/strict')
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, serveLocal, shotsDir, emptyApiFixtures, prefsStore, overlaysClosed } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = shotsDir('backlog-detail')
const BACKLOG_API = '/mobile/api/projects/backlog'
const SAVE_KEY = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i
const backlogWrite = request => request.method() === 'POST' && new URL(request.url()).pathname === BACKLOG_API

// Under page.clock.pauseAt(), React's Suspense throttle (300ms setTimeout after a
// lazy chunk's fallback paints) stalls until the fake clock advances.
async function waitLazyBacklog(page, dialog) {
  const deadline = Date.now() + 10_000
  while (Date.now() < deadline) {
    if (await dialog.waitFor({ timeout: 50 }).then(() => true, () => false)) return
    await page.clock.runFor(100)
  }
  await dialog.waitFor({ timeout: 2500 })
}

function assertDraftWrites(writes, expected) {
  assert.deepEqual(writes.map(({ text, version }) => ({ text, version })), expected)
  for (const { save } of writes) assert.match(save, SAVE_KEY)
  assert.equal(writes[0].save === writes[1].save, expected[0].text === expected[1].text)
}

const backlog = [
  '- [ ] Write the release notes #B3',
  '',
  '## tether',
  '- [ ] Fix flaky share test (codex · pane %1) #B7',
  '  - Target: Passes 50 runs in a row under 30 s',
  '  - teardown races the HTTP worker',
  '- [ ] Add backlog search (claude · pane %2) #B12',
  '  - Doing: claude · pane %9',
  '- [x] Ship gzip (claude) #B5',
  '  - Done: fixed in abc123',
  '',
  '## brisk',
  '- [ ] Zebra item #B9',
  '  - [x] find a zebra',
  '  - [ ] draw the stripes',
  '- [ ] alpha item #B10',
  '',
].join('\n')
let saved = { text: backlog, version: 'v1', limit: 50000 }
const fixture = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  reminders: emptyApiFixtures.reminders,
  undo: emptyApiFixtures.undo,
  sessions: { sessions: [], default_thread: null },
  chat: { messages: [], state: 'Idle', busy: false, earlier: 0, writable: true, approval: null },
  footer: { observed: false, notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '', running: 0, runs: [] },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
  'projects/marks': {}, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
}

async function checkDraftSaves(page, origin, check) {
  const original = '- [ ] Review release notes #B1\n'
  const dialog = page.locator('dialog.backlog-sheet')
  const button = name => dialog.getByRole('button', { name, exact: true })
  const editor = dialog.getByRole('textbox', { name: 'Backlog text' })
  const shot = name => page.screenshot({ path: path.join(SHOTS, `draft-${name}.png`) })
  const alert = dialog.getByRole('alert').filter({ hasText: 'Not saved.' })
  const startWrite = async action => (await Promise.all([
    page.waitForRequest(backlogWrite, { timeout: 3000 }), action(),
  ]))[0]
  const endpoint = '**' + BACKLOG_API

  const scenario = async (name, width, holds, run, sheet = false) => {
    let current = { text: original, version: 'v1', limit: 50000 }
    let committedBeforeReply
    const writes = [], gates = Array.from({ length: holds }, () => Promise.withResolvers())
    const serve = async route => {
      const request = route.request()
      if (!backlogWrite(request)) return committedBeforeReply
        ? route.fulfill({ json: committedBeforeReply, headers: { 'x-fixture-poll': 'committed' } })
        : route.fulfill({ json: current })
      const body = request.postDataJSON()
      const gate = gates[writes.push(body) - 1]
      const status = gate ? await gate.promise : 200
      committedBeforeReply = undefined
      if (status === 409) current = { ...current, text: '- [ ] Saved by another tab #B1\n', version: 'external' }
      if (status !== 200 || body.version !== current.version) {
        return route.fulfill({ status: status === 200 ? 409 : status, json: { error: 'Fixture save refused.' } })
      }
      current = { ...current, text: body.text, version: `v${writes.length + 1}` }
      return route.fulfill({ json: current })
    }
    const finish = async (number, request, status = 200) => {
      gates[number - 1].resolve(status)
      assert.equal((await request.response()).status(), status)
    }
    const commitBeforeReply = text => { committedBeforeReply = { ...current, text, version: 'v2' } }

    await page.route(endpoint, serve)
    try {
      await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
      await page.goto(`${origin}/chat/${sheet ? '' : '?go=backlog'}`, { waitUntil: 'load' })
      if (sheet) {
        const backlogButton = page.getByRole('button', { name: /^Backlog\b/ }).first()
        if (!await backlogButton.isVisible()) await page.getByRole('button', { name: /^(Open sessions(?:\.|$)|(?:Sessions|Menu|Open menu|Home)$)/ }).first().click()
        await backlogButton.click()
      }
      await waitLazyBacklog(page, dialog)
      await button('Edit as text').click()
      assert.equal(await editor.inputValue(), original)
      await run({ finish, writes, commitBeforeReply })
      check(name, true)
    } catch (error) {
      await shot(`failure-${name}`).catch(() => {})
      check(name, false, error.message.split('\n')[0])
    } finally {
      for (const gate of gates) gate.resolve(200)
      await page.unroute(endpoint, serve)
    }
  }

  const now = new Date('2026-12-01T00:00:00Z')
  await page.clock.install({ time: now })
  await page.clock.pauseAt(now.getTime() + 60_000)
  const firstText = original + '- [ ] Saved first edit #B2\n'
  const laterText = firstText + '- [ ] Typed second edit #B3\n'

  await scenario('late edit after Show checklist', 1280, 2, async ({ finish, writes }) => {
    await editor.fill(firstText)
    const first = await startWrite(() => button('Show checklist').click())
    await editor.fill(laterText)
    await shot('show-held')
    const second = await startWrite(() => finish(1, first))
    assert.equal(await editor.inputValue(), laterText)
    await finish(2, second)
    await editor.waitFor({ state: 'detached' })
    await dialog.getByText('Typed second edit', { exact: true }).waitFor()
    assertDraftWrites(writes, [{ text: firstText, version: 'v1' }, { text: laterText, version: 'v2' }])
    assert.equal(await button('Edit as text').evaluate(node => node === document.activeElement), true)
    await shot('show-saved')
  })

  await scenario('revert during a committed autosave and poll', 320, 2, async ({ finish, writes, commitBeforeReply }) => {
    await page.evaluate(() => {
      const json = Response.prototype.json
      Response.prototype.json = function () {
        const data = json.call(this)
        if (this.headers.get('x-fixture-poll') === 'committed') void data.then(() => {
          // The channel runs after the promise handlers that apply this poll in the editor.
          const { port1, port2 } = new MessageChannel()
          port1.onmessage = () => { document.documentElement.dataset.fixturePoll = 'read'; port1.close(); port2.close() }
          port2.postMessage(null)
        })
        return data
      }
    })
    await editor.fill(firstText)
    const first = await startWrite(() => page.clock.runFor(800))
    await editor.fill(original)
    commitBeforeReply(firstText)
    await page.clock.runFor(3000)
    await page.locator('html[data-fixture-poll="read"]').waitFor({ state: 'attached' })
    await button('Show checklist').press('Enter')
    assert.equal(await editor.inputValue(), original)
    const second = await startWrite(() => finish(1, first))
    await finish(2, second)
    await editor.waitFor({ state: 'detached' })
    assertDraftWrites(writes, [{ text: firstText, version: 'v1' }, { text: original, version: 'v2' }])
    assert.equal(await dialog.getByText('Saved first edit', { exact: true }).count(), 0)
    await shot('revert-saved-320')
  })

  await scenario('delayed 409 on sheet close', 320, 2, async ({ finish, writes }) => {
    await editor.fill(firstText)
    const first = await startWrite(() => button('Close').press('Enter'))
    await finish(1, first, 409)
    const conflict = dialog.getByRole('alertdialog', { name: /^The backlog changed/ })
    await conflict.waitFor({ timeout: 2500 })
    assert.equal(await editor.inputValue(), firstText)
    await editor.focus()
    assert.equal(await editor.evaluate(node => node.readOnly && node === document.activeElement), true)
    await shot('close-conflict-320')
    const second = await startWrite(() => button('Keep mine').click())
    await finish(2, second)
    await conflict.waitFor({ state: 'detached' })
    await button('Close').press('Enter')
    await dialog.waitFor({ state: 'detached' })
    await overlaysClosed(page)
    assertDraftWrites(writes, [{ text: firstText, version: 'v1' }, { text: firstText, version: 'external' }])
  }, true)

  await scenario('failed save keeps a revert available to retry', 1280, 2, async ({ finish, writes }) => {
    await editor.fill(firstText)
    const first = await startWrite(() => button('Show checklist').click())
    await editor.fill(original)
    await finish(1, first, 503)
    await alert.waitFor()
    assert.equal(await editor.inputValue(), original)
    const second = await startWrite(() => button('Try now').press('Enter'))
    await finish(2, second)
    await alert.waitFor({ state: 'detached' })
    await button('Show checklist').press('Enter')
    await editor.waitFor({ state: 'detached' })
    assertDraftWrites(writes, [{ text: firstText, version: 'v1' }, { text: original, version: 'v1' }])
  })

  await scenario('poll retries latest text after a 503', 320, 2, async ({ finish, writes }) => {
    await editor.fill(firstText)
    const first = await startWrite(() => page.clock.runFor(800))
    await finish(1, first, 503)
    await alert.waitFor()
    await editor.fill(laterText)
    const second = await startWrite(() => page.clock.runFor(3000))
    assert.equal(await alert.isVisible(), true)
    await finish(2, second)
    await alert.waitFor({ state: 'detached' })
    assert.equal(await editor.inputValue(), laterText)
    assertDraftWrites(writes, [{ text: firstText, version: 'v1' }, { text: laterText, version: 'v1' }])
  })

  await scenario('opening another backlog search keeps the draft', 1280, 2, async ({ finish, writes }) => {
    await editor.fill(firstText)
    const first = await startWrite(() => page.clock.runFor(800))
    await editor.fill(laterText)
    await page.evaluate(() => window.dispatchEvent(new CustomEvent('tether:open-backlog', { detail: { query: 'B3' } })))
    await finish(1, first, 409)
    await dialog.getByRole('alertdialog', { name: /^The backlog changed/ }).waitFor({ timeout: 2500 })
    assert.equal(await editor.inputValue(), laterText)
    const second = await startWrite(() => button('Keep mine').click())
    await finish(2, second)
    await button('Show checklist').press('Enter')
    await dialog.getByText('Typed second edit', { exact: true }).waitFor()
    assert.equal(await dialog.getByRole('searchbox').inputValue(), 'B3')
    assert.equal(await dialog.getByText('Review release notes', { exact: true }).count(), 0)
    assertDraftWrites(writes, [{ text: firstText, version: 'v1' }, { text: laterText, version: 'external' }])
  })

  await scenario('oversized draft shows its limit after a 503', 320, 2, async ({ finish, writes }) => {
    await editor.fill(firstText)
    const first = await startWrite(() => page.clock.runFor(800))
    await finish(1, first, 503)
    await alert.waitFor()
    await editor.fill(original + 'x'.repeat(50_001))
    await dialog.getByText('Keep it under 50,000 characters.', { exact: true }).waitFor({ timeout: 2500 })
    assert.equal(await button('Try now').count(), 0)
    assert.equal(writes.length, 1)
    await editor.fill(laterText)
    const second = await startWrite(() => button('Try now').click())
    await finish(2, second)
    await alert.waitFor({ state: 'detached' })
    assertDraftWrites(writes, [{ text: firstText, version: 'v1' }, { text: laterText, version: 'v1' }])
  })
}

async function checkCloseSaves(page, origin, check) {
  const original = '- [ ] Review release notes #B1\n- [ ] Check the build #B2\n'
  const edited = original + '- [ ] Send the release notes #B3\n'
  const dialog = page.locator('dialog.backlog-sheet')
  const signIn = page.getByRole('heading', { name: 'Sign in', exact: true })
  const alert = dialog.getByRole('alert')
  const button = name => dialog.getByRole('button', { name, exact: true })
  const toggle = name => dialog.getByRole('checkbox', { name, exact: true }).click()
  const escape = () => page.keyboard.press('Escape')
  const closed = async () => {
    await dialog.waitFor({ state: 'detached', timeout: 2500 })
    await overlaysClosed(page)
  }
  const visible = locator => locator.waitFor({ timeout: 2500 })
  const startWrite = async action => (await Promise.all([
    page.waitForRequest(backlogWrite, { timeout: 3000 }), action(),
  ]))[0]
  const endpoint = '**' + BACKLOG_API
  const apiEndpoints = '**/mobile/api/**'
  const now = new Date('2026-12-01T00:00:00Z')
  await page.clock.install({ time: now })
  await page.clock.pauseAt(now.getTime() + 60_000)

  for (const width of [320, 1280]) {
    const scenario = async (name, replies, run, { fullPage = false, conflictText = original + '- [ ] Added by another tab #B9\n' } = {}) => {
      let current = { text: original, version: 'v1', limit: 50000 }
      let signedOut = false
      const writes = [], gates = replies.map(() => Promise.withResolvers())
      const deny = route => route.fulfill({ status: 401, json: { error: 'Fixture signed out.' } })
      const otherApi = route => signedOut ? deny(route) : route.fallback()
      const serve = async route => {
        const request = route.request()
        if (!backlogWrite(request)) return signedOut ? deny(route) : route.fulfill({ json: current })
        const body = request.postDataJSON()
        const number = writes.push(body)
        const status = gates[number - 1] ? await gates[number - 1].promise : 500
        if (status === 'offline') return route.abort()
        if (status === 401) { signedOut = true; return deny(route) }
        if (status === 409) current = { ...current, text: conflictText, version: 'external' }
        if (status !== 200 || body.version !== current.version) {
          return route.fulfill({ status: status === 200 ? 409 : status, json: { error: 'Fixture save refused.' } })
        }
        current = { ...current, text: body.text, version: `saved-${number}` }
        return route.fulfill({ json: current })
      }
      const finish = async (number, request) => {
        const status = replies[number - 1]
        gates[number - 1].resolve(status)
        const response = await request.response()
        assert.equal(response?.status() ?? 'offline', status)
      }
      const shot = label => page.screenshot({ path: path.join(SHOTS, `close-${label}-${width}.png`) })

      await page.route(apiEndpoints, otherApi)
      await page.route(endpoint, serve)
      try {
        await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
        await page.goto(`${origin}/chat/`, { waitUntil: 'load' })
        const backlogButton = page.getByRole('button', { name: /^Backlog\b/ }).first()
        if (width === 320) await page.getByRole('button', { name: /^(Open sessions(?:\.|$)|(?:Sessions|Menu|Open menu|Home)$)/ }).first().click()
        await backlogButton.click()
        await waitLazyBacklog(page, dialog)
        if (fullPage) {
          await button('Open full page').click()
          await visible(page.locator('dialog.backlog-page'))
        }
        await visible(dialog.getByRole('checkbox', { name: 'Review release notes', exact: true }))
        await run({ finish, writes, shot, signInAgain: () => { signedOut = false }, signOut: () => { signedOut = true } })
        check(`${width}px Close ${name}`, true)
      } catch (failure) {
        await shot(`failure-${name}`).catch(() => {})
        check(`${width}px Close ${name}`, false, failure.message.split('\n')[0])
      } finally {
        for (const gate of gates) gate.resolve(500)
        await page.unroute(endpoint, serve)
        await page.unroute(apiEndpoints, otherApi)
      }
    }

    const startToggle = () => startWrite(() => toggle('Review release notes'))
    const waitOnClose = async (write = 'first POST') => {
      await escape()
      await visible(dialog.getByRole('status').filter({ hasText: 'Saving…' })).catch(() => {
        throw new Error(`Close did not keep the editor open with Saving… during the held ${write}`)
      })
      assert.equal(await dialog.getByRole('alertdialog').count(), 0, 'Close asked to discard while the POST was held')
    }
    await scenario('413', [413], async ({ finish, shot }) => {
      const first = await startToggle()
      await waitOnClose()
      await shot('waiting')
      await finish(1, first)
      await visible(alert.filter({ hasText: 'Fixture save refused.' }))
      await escape()
      await closed()
    })
    for (const status of width === 1280 ? [500, 'offline', 403] : [500, 'offline']) {
      await scenario(status, [status], async ({ finish, writes, shot }) => {
        const first = await startToggle()
        await waitOnClose()
        await finish(1, first)
        await visible(alert.filter({ hasText: 'Not saved.' }).getByRole('button', { name: 'Try now' }))
        await escape()
        const confirm = dialog.getByRole('alertdialog', { name: /^Some text is not saved/ })
        await visible(confirm)
        if (status === 500) await shot('leave')
        await confirm.getByRole('button', { name: 'Leave anyway' }).press('Enter')
        await closed()
        assert.equal(writes.length, 1)
      })
    }
    await scenario('409 then two saves', [409, 200, 200], async ({ finish, shot }) => {
      const first = await startToggle()
      await toggle('Check the build')
      await waitOnClose()
      const retry = await startWrite(() => finish(1, first))
      assert.equal(retry.postDataJSON().version, 'external')
      assert.match(retry.postDataJSON().text, /Added by another tab/)
      await waitOnClose('409 retry')
      const second = await startWrite(() => finish(2, retry))
      await waitOnClose('second POST')
      assert.equal(second.postDataJSON().version, 'saved-2')
      assert.match(second.postDataJSON().text, /\[x\] Review release notes.*\n- \[x\] Check the build/)
      assert.equal(await alert.count(), 0)
      await shot('queue')
      await finish(3, second)
      await closed()
    }, { fullPage: width === 1280 })
    if (width === 1280) {
      await scenario('409 removes the target', [409], async ({ finish, writes }) => {
        const first = await startToggle()
        await waitOnClose()
        await finish(1, first)
        await visible(alert.filter({ hasText: 'That item was changed elsewhere' }))
        await escape()
        await closed()
        assert.equal(writes.length, 1)
      }, { conflictText: '- [ ] Check the build #B2\n' })
      const conflicts = [409, 409, 409, 409, 409]
      await scenario('409 exhausts retries', conflicts, async ({ finish }) => {
        let pending = await startToggle()
        await waitOnClose()
        for (let number = 1; number < conflicts.length; number++) {
          const previous = pending
          pending = await startWrite(() => finish(number, previous))
        }
        await finish(conflicts.length, pending)
        await visible(alert.filter({ hasText: 'The backlog keeps changing.' }))
        await escape()
        await visible(dialog.getByRole('alertdialog', { name: /^Some text is not saved/ }))
        await button('Leave anyway').press('Enter')
        await closed()
      })
      await scenario('413 then success', [413, 200], async ({ finish }) => {
        const first = await startToggle()
        await toggle('Check the build')
        await waitOnClose()
        const second = await startWrite(() => finish(1, first))
        await finish(2, second)
        await button('Edit as text').click({ trial: true })
        await visible(alert.filter({ hasText: 'Fixture save refused.' }))
        await escape()
        await closed()
      })
      await scenario('with an unfinished item', [200], async ({ finish }) => {
        const first = await startToggle()
        await dialog.getByRole('textbox', { name: 'New backlog item' }).fill('Still typing')
        await waitOnClose()
        await finish(1, first)
        const confirm = dialog.getByRole('alertdialog', { name: /^Some text is not saved/ })
        await visible(confirm)
        await confirm.getByRole('button', { name: 'Leave anyway' }).press('Enter')
        await closed()
      })
    }

    const signedOutAlert = async () => {
      const notice = alert.filter({ hasText: 'You are signed out.' })
      await visible(notice.or(signIn))
      assert.equal(await signIn.count(), 0, 'The 401 replaced the editor with full-page Sign in')
      const link = notice.getByRole('link', { name: 'Sign in' })
      assert.equal(await link.getAttribute('href'), '/mobile/login?next=/chat/')
      assert.equal(await link.getAttribute('target'), '_blank')
      assert.equal(await link.getAttribute('rel'), 'noopener')
      assert.doesNotMatch(await notice.innerText(), /will keep trying/)
      return notice
    }
    await scenario('draft 401 and retry', [401, 200], async ({ finish, writes, shot }) => {
      await button('Edit as text').click()
      const editor = dialog.getByRole('textbox', { name: 'Backlog text' })
      await editor.fill(edited)
      const first = await startWrite(escape)
      await finish(1, first)
      const notice = await signedOutAlert()
      assert.equal(await editor.inputValue(), edited)
      await shot('draft-signed-out')
      const second = await startWrite(() => notice.getByRole('button', { name: 'Try now' }).press('Enter'))
      await finish(2, second)
      await notice.waitFor({ state: 'detached' })
      assertDraftWrites(writes, [{ text: edited, version: 'v1' }, { text: edited, version: 'v1' }])
      assert.equal(await editor.inputValue(), edited)
      await escape()
      await closed()
      assert.equal(await signIn.count(), 0)
    })
    await scenario('draft 401 after Keep mine', [409, 401, 200], async ({ finish, writes, signInAgain, shot }) => {
      await button('Edit as text').click()
      const editor = dialog.getByRole('textbox', { name: 'Backlog text' })
      await editor.fill(edited)
      const first = await startWrite(escape)
      await finish(1, first)
      const second = await startWrite(() => button('Keep mine').press('Enter'))
      await finish(2, second)
      const notice = await signedOutAlert()
      assert.equal(await editor.inputValue(), edited)
      await shot('conflict-signed-out')
      signInAgain()
      const third = await startWrite(() => notice.getByRole('button', { name: 'Try now' }).press('Enter'))
      await finish(3, third)
      await notice.waitFor({ state: 'detached' })
      assertDraftWrites(writes.slice(1), [{ text: edited, version: 'external' }, { text: edited, version: 'external' }])
      await escape()
      await closed()
    })
    // Typed text that no save holds yet: the session poll's 401 must not swap the editor for Sign in.
    const sessionsDenied = async () => {
      const reply = page.waitForResponse(response => response.url().endsWith('/mobile/api/sessions') && response.status() === 401, { timeout: 3000 })
      await Promise.all([reply, page.clock.runFor(5000)])
      // The clock is paused, so step it to let React commit the 401 before the check.
      await page.clock.runFor(100)
      await page.evaluate(() => new Promise(resolve => queueMicrotask(resolve)))
      assert.equal(await signIn.count(), 0, 'The 401 replaced typed text with full-page Sign in')
    }
    await scenario('typed add box 401', [], async ({ writes, signOut }) => {
      const box = dialog.getByRole('textbox', { name: 'New backlog item' })
      await box.fill('Typed before sign-out')
      signOut()
      await sessionsDenied()
      assert.equal(await box.inputValue(), 'Typed before sign-out')
      assert.equal(writes.length, 0)
      await box.fill('')
      await escape()
      await closed()
    })
    await scenario('typed reword 401', [], async ({ writes, signOut }) => {
      await button('Reword Review release notes').click()
      const box = dialog.getByRole('textbox', { name: 'Reword Review release notes' })
      await box.fill('Reworded before sign-out')
      signOut()
      await sessionsDenied()
      assert.equal(await box.inputValue(), 'Reworded before sign-out')
      assert.equal(writes.length, 0)
    })
    await scenario('checklist 401', [401], async ({ finish, writes, shot }) => {
      const first = await startToggle()
      await finish(1, first)
      const notice = await signedOutAlert()
      await visible(notice.getByRole('button', { name: 'Try now' }))
      // One scheduled GET can check the session. An unauthorized GET does not resend the save.
      const poll = page.waitForResponse(response => response.url().endsWith(BACKLOG_API) && response.request().method() === 'GET' && response.status() === 401, { timeout: 3000 })
      await Promise.all([poll, page.clock.runFor(3000)])
      assert.equal(writes.length, 1)
      await shot('checklist-signed-out')
      await escape()
      await dialog.getByRole('button', { name: 'Leave anyway' }).press('Enter')
      await closed()
      await visible(signIn)
      assert.equal(writes.length, 1)
    })
  }

  const signedOut = route => route.fulfill({ status: 401, json: { error: 'Fixture signed out.' } })
  await page.route(apiEndpoints, signedOut)
  try {
    const reply = page.waitForResponse(response => response.url().endsWith('/mobile/api/sessions') && response.status() === 401, { timeout: 3000 })
    await Promise.all([reply, page.goto(`${origin}/chat/`, { waitUntil: 'load' })])
    await visible(signIn)
    assert.equal(await dialog.count(), 0)
    check('401 without a backlog shows full-page Sign in', true)
  } catch (failure) {
    check('401 without a backlog shows full-page Sign in', false, failure.message.split('\n')[0])
  } finally {
    await page.unroute(apiEndpoints, signedOut)
  }
}

async function checkSaveReplays(page, origin, check) {
  const original = '- [ ] Keep this item #B1\n- [ ] Remove this item #B2\n'
  const dialog = page.locator('dialog.backlog-page')
  const button = name => dialog.getByRole('button', { name, exact: true })
  const error = dialog.getByRole('alert')
  const endpoint = '**' + BACKLOG_API
  const shot = name => page.screenshot({ path: path.join(SHOTS, `save-replay-${name}.png`) })

  const add = async () => {
    await dialog.getByRole('textbox', { name: 'New backlog item' }).fill('Added by this tab')
    await button('Add').click()
  }
  const remove = () => button('Delete Remove this item').click()
  const waitForSave = action => Promise.all([
    page.waitForResponse(response => backlogWrite(response.request()) && response.ok(), { timeout: 3000 }),
    action(),
  ]).then(([response]) => response.json())

  for (const width of [320, 1280]) {
    const scenario = async (name, write, verify, { loseAt = 1, foreign = false } = {}) => {
      let current = { text: original, version: 'v1', limit: 50000, next_id: 3 }
      const keys = new Set(), writes = []
      const serve = async route => {
        const request = route.request()
        if (!backlogWrite(request)) return route.fulfill({ json: current })
        const body = request.postDataJSON()
        writes.push(body)
        if (keys.has(body.save)) return route.fulfill({ json: { ...current, replayed: true } })
        if (body.version !== current.version) return route.fulfill({ status: 409, json: { error: 'Fixture save refused.' } })
        current = { ...current, text: body.text, version: `v${writes.length + 1}` }
        if (body.save) keys.add(body.save)
        if (writes.length !== loseAt) return route.fulfill({ json: current })
        return route.abort()
      }

      await page.route(endpoint, serve)
      try {
        await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
        await page.goto(`${origin}/chat/?go=backlog`, { waitUntil: 'load' })
        await waitLazyBacklog(page, dialog)
        await button('Keep this item').waitFor()
        await write()
        await error.filter({ hasText: 'Not saved.' }).waitFor({ timeout: 3000 })
        if (foreign) current = { ...current, text: current.text + '- [ ] Added by another writer #B50\n', version: 'external' }
        const reply = await waitForSave(() => page.clock.runFor(3000))
        await error.filter({ hasText: 'Not saved.' }).waitFor({ state: 'detached' })
        await verify()
        assert.equal(await error.count(), 0)
        assert.equal(reply.replayed, true)
        assert.equal(reply.version, current.version)
        assert.equal(writes.length, loseAt + 1)
        for (const { save } of writes) assert.match(save, SAVE_KEY)
        assert.deepEqual(writes.at(-1), writes.at(-2))
        assert.equal(keys.size, loseAt)
        await shot(`${name}-${width}`)
        await button('Close').press('Enter')
        await dialog.waitFor({ state: 'detached' })
        await overlaysClosed(page)
        check(`${width}px replay ${name}`, true)
      } catch (failure) {
        await shot(`failure-${name}-${width}`).catch(() => {})
        check(`${width}px replay ${name}`, false, failure.message.split('\n')[0])
      } finally {
        await page.unroute(endpoint, serve)
      }
    }

    const addedOnce = async () => {
      await button('Added by this tab').waitFor()
      assert.equal(await button('Added by this tab').count(), 1)
    }
    await scenario('add', add, addedOnce)
    await scenario('undo-delete', async () => {
      await waitForSave(remove)
      await button('Undo').click()
    }, async () => assert.equal(await button('Remove this item').count(), 1), { loseAt: 2 })
    await scenario('delete', remove, async () => assert.equal(await button('Remove this item').count(), 0))
    const editor = dialog.getByRole('textbox', { name: 'Backlog text' })
    const draft = original + '- [ ] Typed in text mode #B3\n'
    await scenario('text-mode', async () => {
      await button('Edit as text').click()
      await editor.fill(draft)
      await page.clock.runFor(800)
    }, async () => {
      assert.equal(await dialog.getByRole('alertdialog').count(), 0)
      assert.equal(await editor.inputValue(), draft)
    })
    await scenario('another-writer', add, async () => {
      await button('Added by another writer').waitFor()
      await addedOnce()
    }, { foreign: true })
  }
}

async function main() {
  let browser, page, server, failed = 0
  const pageErrors = [], posts = []
  const check = (name, ok, why = '') => { if (ok) console.log(`ok ${name}`); else { failed++; console.log(`FAIL ${name} ${why}`) } }
  try {
    await fs.mkdir(SHOTS, { recursive: true })
    server = http.createServer(async (req, res) => {
      const url = new URL(req.url, 'http://127.0.0.1')
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (!url.pathname.startsWith('/chat/') || url.pathname.endsWith('/sw.js') || !(file === path.join(DIST, 'index.html') || file.startsWith(DIST + path.sep))) { res.writeHead(404); res.end(); return }
      try {
        const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
        const bytes = await fs.readFile(file)
        res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream', 'Cache-Control': 'no-store' }); res.end(bytes)
      } catch { res.writeHead(404); res.end() }
    })
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://localhost:${server.address().port}`
    browser = await getBrowser()
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('Shared browser has no context or already has three tabs')
    page = await context.newPage()
    page.setDefaultTimeout(10000)
    page.on('pageerror', error => pageErrors.push(error.stack)); page.on('console', message => {
      const url = message.location().url
      const expected = (url.endsWith(BACKLOG_API) && /status of (403|409|413|500|503)\b|net::ERR_FAILED/.test(message.text()))
        || (url.includes('/mobile/api/') && /status of 401\b/.test(message.text()))
      if (message.type() === 'error' && !expected) pageErrors.push(message.text().slice(0, 300))
    })
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
    await page.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore()
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname === '/mobile/api/prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
      if (url.pathname.includes('/api/')) {
        const endpoint = url.pathname.split('/api/')[1]
        if (endpoint === 'projects/backlog') {
          if (request.method() === 'POST') { const body = request.postDataJSON(); posts.push(body); saved = { ...saved, text: body.text, version: `v${posts.length + 1}` } }
          return route.fulfill({ json: saved })
        }
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        return route.fulfill({ json: fixture[endpoint] || {} })
      }
      if (url.origin === origin && url.pathname.startsWith('/chat/')) return serveLocal(route)
      return route.abort('blockedbyclient')
    })
    await page.addInitScript(() => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      if (!sessionStorage.getItem('kept')) { localStorage.clear(); sessionStorage.setItem('kept', '1') }
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'light', voiceOff: true, voiceSound: false }))
    })
    if (process.argv.includes('--draft-saves')) {
      await checkDraftSaves(page, origin, check)
      return
    }
    if (process.argv.includes('--close-saves')) {
      await checkCloseSaves(page, origin, check)
      return
    }
    const overflow = () => page.evaluate(() => document.documentElement.scrollWidth > innerWidth)
    // Loading bones reuse the row classes (Backlog.tsx BacklogBones); only loaded rows carry data-backlog-key.
    const titles = scope => scope.locator('.backlog-row[data-backlog-key] .backlog-text-line').allInnerTexts()

    for (const [width, height] of [[1280, 860], [390, 844], [320, 640]]) {
      const at = `${width}px`
      await page.setViewportSize({ width, height })
      if (width !== 1280) await page.evaluate(() => localStorage.removeItem('tether.backlogView'))
      await page.goto(`${origin}/chat/?go=backlog`, { waitUntil: 'load' })
      const sheet = page.locator('dialog.backlog-page')
      await sheet.locator('.backlog-row[data-backlog-key]').first().waitFor()
      check(`${at} ?go=backlog opens the page`, await sheet.isVisible())
      check(`${at} page fills the width`, (await sheet.boundingBox()).width >= Math.min(width - 48, 1440) - 1)
      check(`${at} plain list keeps the saved order`, JSON.stringify(await titles(sheet)) === JSON.stringify(['Write the release notes', 'Fix flaky share test', 'Add backlog search', 'Zebra item', 'alpha item']))
      check(`${at} views show counts`, (await sheet.getByRole('button', { name: /In progress/ }).innerText()).includes('1'))
      check(`${at} no page overflow`, !(await overflow()))
      await page.screenshot({ path: path.join(SHOTS, `page-${width}.png`) })

      if (width === 1280 || width === 320) {
        const poll = Promise.withResolvers()
        const release = Promise.withResolvers()
        const endpoint = '**/mobile/api/projects/backlog'
        const text = 'Item just sent by the outbox'
        const fresh = { ...saved, text: `- [ ] ${text} #B99\n${saved.text}`, version: 'replayed' }
        const older = { ...saved, version: 'stale' }
        await page.evaluate(() => {
          const fetch = window.fetch
          window.fetch = async (url, init) => {
            if (String(url).endsWith('/projects/backlog') && init?.method === 'GET' && init.priority !== 'low') {
              init = { ...init, headers: { ...init.headers, 'x-fixture-backlog-panel': '1' } }
            }
            const response = await fetch(url, init)
            if (response.headers.has('x-fixture-stale-poll')) {
              const json = response.json.bind(response)
              response.json = async () => {
                const payload = await json()
                requestAnimationFrame(() => requestAnimationFrame(() => { window.stalePollRead = true }))
                return payload
              }
            }
            return response
          }
        })
        let held = false
        const routeLoad = async route => {
          if (!route.request().headers()['x-fixture-backlog-panel']) return route.fallback()
          if (!held) {
            held = true
            poll.resolve()
            await release.promise
            return route.fulfill({ json: older, headers: { 'x-fixture-stale-poll': '1' } })
          }
          return route.fulfill({ json: fresh })
        }
        await page.route(endpoint, routeLoad)
        try {
          // Start the panel poll now. The change event then starts a separate refresh.
          await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
          await Promise.race([poll.promise, page.waitForEvent('close').then(() => { throw new Error('Page closed before poll') })])
          await page.evaluate(() => window.dispatchEvent(new Event('tether-backlog-changed')))
          const item = sheet.getByText(text, { exact: true })
          await item.waitFor()
          release.resolve()
          await page.waitForFunction(() => window.stalePollRead === true)
          check(`${at} older poll keeps the item from the outbox refresh`, await item.isVisible())
        } finally {
          release.resolve()
          await page.unroute(endpoint, routeLoad)
          await page.evaluate(() => window.dispatchEvent(new Event('tether-backlog-changed')))
          await sheet.getByText(text, { exact: true }).waitFor({ state: 'detached' })
        }
      }

      // Search: every word, any case, details and target too. A match is marked.
      const search = sheet.getByRole('searchbox', { name: 'Search the backlog' })
      check(`${at} target shows on the row`, (await sheet.locator('.backlog-row[data-backlog-key="B7"] .backlog-target').innerText()).includes('Passes 50 runs in a row under 30 s'))
      await search.fill('50 runs')
      check(`${at} search reads target`, JSON.stringify(await titles(sheet)) === JSON.stringify(['Fix flaky share test']))
      check(`${at} target match is marked`, (await sheet.locator('.backlog-target mark').first().innerText()) === '50')
      await search.fill('TEARDOWN')
      check(`${at} search reads details`, JSON.stringify(await titles(sheet)) === JSON.stringify(['Fix flaky share test']))
      check(`${at} drag is off while searching`, !(await sheet.locator('.backlog-grip').count()))
      await search.fill('flaky')
      check(`${at} title match is marked`, (await sheet.locator('mark').first().innerText()) === 'flaky')
      check(`${at} status says what is shown`, (await sheet.locator('.backlog-status').innerText()).startsWith('1 shown · 5 open'))
      await search.fill('flkay shre')
      check(`${at} typos find the item (the sidebar's matcher)`, JSON.stringify(await titles(sheet)) === JSON.stringify(['Fix flaky share test']))
      await search.press('Escape')
      check(`${at} Escape clears the search, the page stays`, (await search.inputValue()) === '' && await sheet.isVisible())
      await search.fill('nothing like this')
      check(`${at} empty result offers Clear filters`, await sheet.getByText('Nothing matches').isVisible())
      await sheet.locator('.backlog-empty').getByRole('button', { name: 'Clear filters' }).click()
      check(`${at} Clear filters brings the list back`, (await titles(sheet)).length === 5)

      // Views and projects.
      await sheet.getByRole('button', { name: /^Done/ }).first().click()
      check(`${at} Done view`, JSON.stringify(await titles(sheet)) === JSON.stringify(['Ship gzip']))
      await sheet.getByRole('button', { name: /^Open/ }).first().click()
      await sheet.getByRole('button', { name: /^brisk/ }).click()
      check(`${at} project filter`, JSON.stringify(await titles(sheet)) === JSON.stringify(['Zebra item', 'alpha item']))
      check(`${at} reorder inside one project`, (await sheet.locator('.backlog-grip').count()) === 2)
      await sheet.getByRole('button', { name: 'Order: Manual order' }).click()
      await page.getByRole('option', { name: 'A to Z' }).click()
      check(`${at} A to Z`, JSON.stringify(await titles(sheet)) === JSON.stringify(['alpha item', 'Zebra item']))
      await sheet.getByRole('button', { name: /^All projects/ }).click()
      await sheet.getByRole('button', { name: 'Added by: Anyone' }).click()
      await page.getByRole('option', { name: /^Codex/ }).click()
      check(`${at} added by Codex`, JSON.stringify(await titles(sheet)) === JSON.stringify(['Fix flaky share test']))
      check(`${at} no page overflow (filtered)`, !(await overflow()))
      await page.screenshot({ path: path.join(SHOTS, `page-filtered-${width}.png`) })
      await page.keyboard.press('Escape')
      await sheet.waitFor({ state: 'detached' })
      await overlaysClosed(page)
    }

    // The order and "Added by" stay per browser; the search does not.
    await page.setViewportSize({ width: 1280, height: 860 })
    await page.goto(`${origin}/chat/`, { waitUntil: 'load' })
    await page.locator('.app-shell').waitFor()
    await page.getByRole('button', { name: /^Backlog/ }).first().waitFor()
    await page.keyboard.press('Alt+KeyB')
    const small = page.locator('dialog.backlog-sheet:not(.backlog-page)')
    await small.locator('.backlog-row[data-backlog-key]').first().waitFor()
    check('⌥B opens the sheet', await small.isVisible())
    check('the sheet keeps A to Z and Codex', JSON.stringify(await titles(small)) === JSON.stringify(['Fix flaky share test']))
    await small.getByRole('button', { name: 'Added by: Codex' }).click()
    await page.getByRole('option', { name: /^Anyone/ }).click()
    await small.getByRole('button', { name: 'Order: A to Z' }).click()
    await page.getByRole('option', { name: 'Manual order' }).click()
    check('sheet back to the saved order', (await titles(small))[0] === 'Write the release notes')
    await page.keyboard.press('/')
    check('"/" goes to the search', await small.getByRole('searchbox').evaluate(node => node === document.activeElement))
    await page.screenshot({ path: path.join(SHOTS, 'sheet-1280.png') })
    await page.keyboard.type('release')
    await small.getByRole('textbox', { name: 'New backlog item' }).first().fill('half typed')
    await small.getByRole('button', { name: 'Open full page' }).click()
    const grown = page.locator('dialog.backlog-page')
    await grown.waitFor()
    check('the full page keeps the search and the typed text', (await grown.getByRole('searchbox').inputValue()) === 'release' && (await grown.getByRole('textbox', { name: 'New backlog item' }).first().inputValue()) === 'half typed')
    await grown.getByRole('textbox', { name: 'New backlog item' }).first().fill('')
    await page.keyboard.press('Escape')
    await page.locator('dialog.backlog-sheet').waitFor({ state: 'detached' })
    await page.keyboard.press('Alt+Shift+KeyB')
    await page.locator('dialog.backlog-page').waitFor()
    check('⌥⇧B opens the page', true)
    await page.keyboard.press('Escape')
    await page.locator('dialog.backlog-sheet').waitFor({ state: 'detached' })

    // ⌥Space: search from anywhere, backlog items included. A saved "Added by" must not hide the item picked here.
    await page.evaluate(() => localStorage.setItem('tether.backlogView', JSON.stringify({ sort: 'manual', who: 'codex' })))
    await page.keyboard.press('Control+KeyK')
    await page.locator('dialog.command-menu').waitFor()
    check('⌘K opens search on Home', true)
    await page.keyboard.press('Control+KeyK')
    await page.locator('dialog.command-menu').waitFor({ state: 'detached' })
    await page.keyboard.press('Alt+Space')
    const menu = page.locator('dialog.command-menu')
    await menu.waitFor()
    check('⌥Space opens search', await menu.getByRole('combobox').evaluate(node => node === document.activeElement))
    await page.keyboard.type('gzip')
    await menu.locator('#command-list').getByText('Ship gzip').waitFor()
    check('search finds a done backlog item', (await menu.locator('.command-row', { hasText: 'Ship gzip' }).innerText()).includes('B5'))
    check('search offers the whole backlog', await menu.getByText('Search the backlog for “gzip”').isVisible())
    await page.screenshot({ path: path.join(SHOTS, 'search-1280.png') })
    await page.keyboard.press('Enter')
    const found = page.locator('dialog.backlog-page')
    await found.locator('.backlog-row[data-backlog-key]').first().waitFor()
    check('Enter opens the item on the page, in Done too', JSON.stringify(await titles(found)) === JSON.stringify(['Ship gzip']) && (await found.getByRole('searchbox').inputValue()) === 'B5')
    await found.getByRole('textbox', { name: 'New backlog item' }).fill('half typed')
    await found.getByRole('button', { name: 'Show as a sheet' }).click()
    const shrunk = page.locator('dialog.backlog-sheet:not(.backlog-page)')
    await shrunk.waitFor()
    check('the sheet keeps the search from the menu and the typed text', (await shrunk.getByRole('searchbox').inputValue()) === 'B5' && (await shrunk.getByRole('textbox', { name: 'New backlog item' }).inputValue()) === 'half typed')
    await shrunk.getByRole('textbox', { name: 'New backlog item' }).fill('')
    await shrunk.getByRole('button', { name: 'Open full page' }).click()
    await found.waitFor()
    await page.keyboard.press('Escape')
    await page.keyboard.press('Escape')
    await found.waitFor({ state: 'detached' })
    await page.keyboard.press('Alt+Space')
    await menu.waitFor()
    await page.keyboard.press('Alt+Space')
    await menu.waitFor({ state: 'detached' })
    check('⌥Space again closes search', true)
    await page.setViewportSize({ width: 390, height: 844 })
    await page.keyboard.press('Alt+Space')
    await menu.waitFor()
    await page.keyboard.type('zebra')
    await menu.getByText('Zebra item').waitFor()
    check('390px search fits', !(await overflow()) && (await menu.boundingBox()).width <= 390)
    await page.screenshot({ path: path.join(SHOTS, 'search-390.png') })
    check('no saves from filtering', !posts.length, JSON.stringify(posts))
    await page.keyboard.press('Escape')
    await menu.waitFor({ state: 'detached' })
    await overlaysClosed(page)

    // B76: an item's details beside the list (1200px and wider) or over it. Esc or Back closes them and gives the cursor back to the row.
    for (const [width, height] of [[1280, 860], [390, 844], [320, 640]]) {
      const at = `${width}px`, beside = width >= 1200
      await page.setViewportSize({ width, height })
      await page.evaluate(() => localStorage.removeItem('tether.backlogView'))
      await page.goto(`${origin}/chat/?go=backlog`, { waitUntil: 'load' })
      const sheet = page.locator('dialog.backlog-page')
      await sheet.locator('.backlog-row[data-backlog-key]').first().waitFor()
      const pane = sheet.locator('#backlog-detail')
      const flaky = sheet.locator('button.backlog-open', { hasText: /^Fix flaky share test$/ })
      await flaky.click()
      await pane.waitFor()
      check(`${at} detail pane shows target`, (await pane.locator('.backlog-detail-target').innerText()).includes('Passes 50 runs in a row under 30 s'))
      if (!beside) {
        await pane.getByRole('button', { name: 'Back to the list' }).click()
        await pane.waitFor({ state: 'detached' })
      }
      // A CSS locator: under the narrow overlay the list is hidden, and role queries skip hidden rows.
      const zebra = sheet.locator('button.backlog-open', { hasText: /^Zebra item$/ })
      await zebra.click()
      await pane.waitFor()
      check(`${at} the title opens the details`, (await pane.locator('#backlog-detail-title').innerText()) === 'Zebra item' && (await zebra.getAttribute('aria-current')) === 'true')
      check(`${at} details ${beside ? 'beside' : 'over'} the list`, beside
        ? (await pane.boundingBox()).x >= (await sheet.locator('.backlog-main').boundingBox()).x + 300 && !(await pane.evaluate(node => node.classList.contains('overlay')))
        : await pane.evaluate(node => node.classList.contains('overlay')) && await sheet.locator('.backlog-main').evaluate(node => node.inert) && await sheet.locator('.backlog-nav').evaluate(node => node.inert))
      check(`${at} narrow: the cursor goes to the title`, beside || await pane.locator('#backlog-detail-title').evaluate(node => node === document.activeElement))
      check(`${at} steps show progress`, /\d of 2/.test(await pane.locator('#backlog-detail-steps').innerText()))
      check(`${at} project and ID`, (await pane.locator('.backlog-detail-bar').innerText()).includes('brisk') && await pane.getByRole('button', { name: 'Copy ID B9' }).isVisible())
      check(`${at} no page overflow (details)`, !(await overflow()))
      await page.screenshot({ path: path.join(SHOTS, `detail-${width}.png`) })
      if (beside) {
        await page.keyboard.press('j')
        check(`${at} J shows the next item`, (await pane.locator('#backlog-detail-title').innerText()) === 'alpha item')
        await page.keyboard.press('k')
        await page.keyboard.press('ArrowUp')
        check(`${at} K and ↑ go back`, (await pane.locator('#backlog-detail-title').innerText()) === 'Add backlog search'
          && await sheet.getByRole('button', { name: 'Add backlog search', exact: true }).evaluate(node => node === document.activeElement))
        await page.keyboard.press('ArrowDown')
        const saves = posts.length
        const [stepSave] = await Promise.all([
          page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith('/api/projects/backlog')),
          pane.getByRole('checkbox', { name: 'draw the stripes' }).check(),
        ])
        await pane.getByText('2 of 2').waitFor()
        check(`${at} a step saves from the details`, stepSave.ok() && posts.length === saves + 1 && posts.at(-1).text.includes('  - [x] draw the stripes'))
        // An agent renames the item during a Reword: Tether asks before it writes over the new title.
        const agentSaves = text => { saved = { ...saved, text, version: `agent${Date.now()}` } }
        await pane.getByRole('button', { name: 'Reword' }).click()
        await pane.getByRole('textbox', { name: 'Reword Zebra item' }).fill('Zebra mine')
        agentSaves(saved.text.replace('Zebra item #B9', 'Zebra theirs #B9'))
        await page.waitForTimeout(3600)
        await page.keyboard.press('Enter')
        const clash = pane.getByRole('alertdialog')
        check(`${at} a Reword over an agent's rename asks first`, await clash.isVisible() && (await clash.innerText()).includes('Zebra theirs') && !posts.some(post => post.text.includes('Zebra mine')))
        await clash.getByRole('button', { name: 'Keep theirs' }).click()
        check(`${at} Keep theirs keeps the agent's title`, (await pane.locator('#backlog-detail-title').innerText()) === 'Zebra theirs')
        // The item goes during a Reword: the words stay, with a way to add them back.
        await pane.getByRole('button', { name: 'Reword' }).click()
        await pane.getByRole('textbox', { name: 'Reword Zebra theirs' }).fill('Zebra kept')
        agentSaves(saved.text.replace(/- \[ \] Zebra theirs #B9\n(  - .*\n)*/, ''))
        await pane.getByText('This item is gone').waitFor({ timeout: 6000 })
        check(`${at} a gone item keeps the new wording`, (await pane.innerText()).includes('Zebra kept'))
        const [addSave] = await Promise.all([
          page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith('/api/projects/backlog')),
          pane.getByRole('button', { name: 'Add as a new item' }).click(),
        ])
        await page.waitForFunction(() => document.querySelector('#backlog-detail .backlog-detail-kept') === null)
        check(`${at} Add as a new item saves the words`, addSave.ok() && posts.at(-1).text.includes('- [ ] Zebra kept'))
        agentSaves(backlog)
        await pane.locator('#backlog-detail-title', { hasText: /^Zebra item$/ }).waitFor({ timeout: 6000 })
        await zebra.focus()
        // ⌘/ over the page, then Esc: the cursor goes back to the row, so the next Esc closes only the details.
        await page.keyboard.press('Control+Slash')
        await page.locator('dialog.shortcuts-sheet').waitFor()
        await page.keyboard.press('Escape')
        await page.locator('dialog.shortcuts-sheet').waitFor({ state: 'detached' })
        await page.waitForTimeout(100)
        check(`${at} closing the shortcuts gives the cursor back to the row`, await zebra.evaluate(node => node === document.activeElement))
        await page.keyboard.press('Escape')
      } else if (width === 390) {
        // The details cover the list here, so Undo and save errors show in the pane.
        await pane.getByRole('button', { name: 'Delete' }).click()
        await pane.getByText('This item is gone').waitFor()
        const undo = pane.getByRole('button', { name: 'Undo' })
        check(`${at} Undo shows over the list`, await undo.isVisible())
        await page.screenshot({ path: path.join(SHOTS, `detail-undo-${width}.png`) })
        await undo.click()
        await pane.locator('#backlog-detail-title', { hasText: /^Zebra item$/ }).waitFor()
        check(`${at} Undo brings the item back`, true)
        await pane.getByRole('button', { name: 'Back to the list' }).click()
      }
      else await page.keyboard.press('Escape')
      await pane.waitFor({ state: 'detached' })
      // closeDetail() moves the cursor in the next animation frame, after the pane leaves; a slow runner can check first.
      const refocused = await page.waitForFunction(node => node === document.activeElement, await zebra.elementHandle(), { timeout: 2000 }).then(() => true, () => false)
      check(`${at} closing gives the cursor back to the row`, refocused)
      check(`${at} the page stays open`, await sheet.isVisible())
      await page.keyboard.press('Escape')
      await sheet.waitFor({ state: 'detached' })
      await overlaysClosed(page)
    }

    // ⌘/ (Ctrl+/ off a Mac) opens the keyboard shortcuts on any screen, including over a sheet.
    await page.setViewportSize({ width: 1280, height: 860 })
    await page.goto(`${origin}/chat/`, { waitUntil: 'load' })
    await page.getByRole('heading', { name: 'Space for your next task.' }).waitFor()
    const keys = page.locator('dialog.shortcuts-sheet')
    await page.keyboard.press('Control+Slash')
    await keys.waitFor()
    check('⌘/ opens the shortcuts on Home', await keys.getByRole('heading', { name: 'Keyboard shortcuts' }).isVisible())
    await keys.getByRole('searchbox', { name: 'Find a shortcut' }).fill('split')
    check('the filter finds a key by its action', JSON.stringify(await keys.locator('dt').allInnerTexts()) === JSON.stringify(['Split right']))
    await keys.getByRole('searchbox', { name: 'Find a shortcut' }).fill('zzz')
    check('no match says so', await keys.getByText('No shortcut matches “zzz”.').isVisible())
    await page.keyboard.press('Escape')
    check('Esc clears the filter first', (await keys.getByRole('searchbox').inputValue()) === '' && await keys.isVisible())
    await page.screenshot({ path: path.join(SHOTS, 'shortcuts-1280.png') })
    await page.keyboard.press('Control+Slash')
    await keys.waitFor({ state: 'detached' })
    check('⌘/ again closes them', true)
    await page.keyboard.press('?')
    check('? leaves the shortcuts closed', await keys.isHidden())
    await page.keyboard.press('Control+Slash')
    await keys.waitFor()
    check('Ctrl+/ still opens the shortcuts after ?', true)
    await page.keyboard.press('Escape')
    await keys.waitFor({ state: 'detached' })
    await page.keyboard.press('Alt+Shift+KeyB')
    await page.locator('dialog.backlog-page .backlog-row[data-backlog-key]').first().waitFor()
    await page.keyboard.press('Control+Slash')
    await keys.waitFor()
    check('⌘/ works over the backlog page', true)
    await page.keyboard.press('Escape')
    await keys.waitFor({ state: 'detached' })
    check('Esc closes only the shortcuts', await page.locator('dialog.backlog-page').isVisible())
    await page.keyboard.press('Escape')
    await page.locator('dialog.backlog-page').waitFor({ state: 'detached' })

    for (const [width, height] of [[390, 844], [320, 640]]) {
      await page.setViewportSize({ width, height })
      await page.keyboard.press('Control+Slash')
      await keys.waitFor()
      check(`${width}px shortcuts fit`, !(await overflow()) && (await keys.boundingBox()).width <= width)
      await page.screenshot({ path: path.join(SHOTS, `shortcuts-${width}.png`) })
      await page.keyboard.press('Control+Slash')
      await keys.waitFor({ state: 'detached' })
    }

    // Settings › Keyboard shortcuts lists the same keys, and its search finds one.
    await page.setViewportSize({ width: 1280, height: 860 })
    await page.getByRole('button', { name: 'Settings', exact: true }).first().click()
    const settings = page.locator('dialog.preferences')
    await settings.waitFor()
    await settings.getByRole('button', { name: /Keyboard shortcuts/ }).click()
    check('Settings has a Keyboard shortcuts section', await settings.getByRole('heading', { name: 'Backlog', exact: true }).isVisible() && await settings.getByText('Split right').isVisible())
    await page.screenshot({ path: path.join(SHOTS, 'settings-shortcuts-1280.png') })
    await settings.getByRole('searchbox', { name: 'Search settings' }).fill('grid of four')
    await settings.getByRole('searchbox', { name: 'Search settings' }).focus()
    await page.keyboard.press('Control+Slash')
    await keys.waitFor()
    await page.keyboard.press('Escape')
    await keys.waitFor({ state: 'detached' })
    await page.waitForTimeout(100)
    check('closing the shortcuts over Settings gives the cursor back', await settings.getByRole('searchbox', { name: 'Search settings' }).evaluate(node => node === document.activeElement))
    check('a Settings search finds a key', await settings.locator('dt', { hasText: 'Grid of four' }).isVisible() && (await settings.locator('.shortcuts-rows').count()) === 1)

    // A resumed Doing tab and its reviewer can both match an item. The Doing tab opens first even if the reviewer
    // already matches by name and is listed first in the session.
    const pane = (id, index, name, thread, extra = {}) => ({ id, tmux_session: '$9', label: `Tether:0.${index}`,
      pane_name: name, agent: 'claude', dir: '/srv/tether', state: 'Idle', thread, writable: true, approval: null, ...extra })
    fixture.sessions = { default_thread: null, groups: { '$9': [{ id: 'parent', name: 'Parent of all', project: '' }] }, sessions: [
      pane('%231', 0, 'B606 review', 'review-chat', { agent: 'codex' }),
      pane('%230', 1, 'Tether Bugs', 'resumed-chat', { group: 'parent', reviewers: ['%231'], state: 'Working' }),
      pane('%165', 2, 'Unrelated', 'other-chat'),
    ] }
    saved = { ...saved, text: [
      '## tether',
      '- [ ] Fix touch input backlog (claude · pane %165 · chat resumed-chat) #B606',
      '  - Doing: claude · tmux $9 · pane %165 · chat resumed-chat',
      '- [ ] Added from the resumed chat (claude · pane %165 · chat resumed-chat) #B608',
      '- [x] Checked from the resumed chat (claude · pane %165 · chat resumed-chat) #B609',
      '  - Doing: claude · tmux $9 · pane %165 · chat resumed-chat',
      '- [ ] Closed old run #B607',
      '  - Doing: claude · pane %165 · chat deadbeef-closed',
      ...Array.from({ length: 50 }, (_, index) => `- [ ] Backlog fixture #B${700 + index}`),
    ].join('\n') }
    const now = Date.now() / 1000
    fixture['work/board'].items = Array.from({ length: 51 }, (_, index) => ({ id: `T-${index}`, project: 'shop', title: `Backlog work ${index}`,
      stage: 'ready', qa: false, ask: null, askFrom: null, refs: [], tabs: [], history: [], source: '', created: now, updated: now, doneAt: null, jira: null, version: 3 }))
    await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => { window.copiedChat = text } } }))
    await page.goto(`${origin}/chat/?go=backlog`, { waitUntil: 'load' })
    const linkedBacklog = page.locator('dialog.backlog-page')
    const openTag = linkedBacklog.getByRole('button', { name: 'In progress in claude · Tether Bugs · Tether: open tab' })
    await openTag.waitFor()
    check('Added-by tag also links to the resumed chat, once: not beside a Doing tag for the same chat', await linkedBacklog.getByRole('button', { name: 'Added by claude · Tether Bugs · Tether: open tab' }).count() === 1)
    const closedTag = linkedBacklog.locator('button.backlog-tag-closed')
    check('closed tag says the tab is closed and has a dashed border', await closedTag.innerText() === 'claude · deadbeef · tab closed' &&
      await closedTag.evaluate(node => getComputedStyle(node).borderStyle === 'dashed' && /closed.*copy the chat ID/.test(node.title)))
    await page.screenshot({ path: path.join(SHOTS, 'backlog-linked-tags-1280.png') })
    await page.setViewportSize({ width: 320, height: 640 })
    await closedTag.scrollIntoViewIfNeeded()
    check('320px open and closed tags fit', await openTag.isVisible() && await closedTag.isVisible() && !(await overflow()))
    await page.screenshot({ path: path.join(SHOTS, 'backlog-linked-tags-320.png') })
    await page.setViewportSize({ width: 1280, height: 860 })
    await closedTag.click()
    await page.waitForFunction(() => document.querySelector('button.backlog-tag-closed')?.textContent === 'Copied')
    check('closed tag copies the full chat ID', await page.evaluate(() => window.copiedChat) === 'deadbeef-closed')
    await linkedBacklog.getByRole('button', { name: /^Done/ }).first().click()
    const checked = linkedBacklog.locator('li, .backlog-item').filter({ hasText: 'Checked from the resumed chat' }).first()
    await checked.waitFor()
    check('a checked item with a Doing line keeps its Added-by tag', await checked.getByRole('button', { name: 'Added by claude · Tether Bugs · Tether: open tab' }).count() === 1)
    await linkedBacklog.getByRole('button', { name: /^Open/ }).first().click()
    await openTag.click()
    await linkedBacklog.waitFor({ state: 'detached' })
    const chat = id => page.locator(`.chat-panel[data-pane="${id}"]`).first()
    await chat('%230').waitFor()
    check('the Doing tag opens the resumed tab', true)

    // Start in the reviewer so Enter must actually change the selected tab.
    await page.keyboard.press('Control+KeyK')
    const search = menu.getByRole('combobox')
    await search.fill('B606 review')
    await menu.getByRole('option', { name: /Tether · B606 review/ }).click()
    await chat('%231').waitFor()
    const filters = menu.getByRole('group', { name: 'Show results' })
    const filter = label => filters.getByRole('button', { name: new RegExp(`^${label}`) })
    const filterCount = label => filter(label).locator('.command-filter-count').textContent()
    const groups = () => menu.locator('.command-group').allTextContents()
    const active = menu.locator('[aria-selected=true]')
    await page.keyboard.press('Control+KeyK')
    check('empty search hides filters', await filters.count() === 0)
    await search.fill('606')
    await menu.getByText('Doing B606 · Parent of all · Claude · Working', { exact: true }).waitFor()
    check('tab first, with Doing and reviewer hints', (await groups()).join(',') === 'Tabs,Backlog,Create' &&
      (await active.innerText()).includes('Tether Bugs') && (await active.locator('.command-type').textContent()) === 'Tab' &&
      (await menu.getByText(/^Reviews B606/).count()) === 1)
    check('counts exclude the backlog search and Create rows', await filterCount('All') === '3' && await filterCount('Tabs') === '2' &&
      await filterCount('Backlog') === '1' && await filters.getByRole('button').count() === 3)
    await search.press('Tab')
    check('Tab reaches the filter buttons with a tab result active', await filter('All').evaluate(node => node === document.activeElement))
    await search.focus()
    await search.press('ArrowDown')
    await filter('Backlog').click()
    check('filter click narrows the rows and resets selection without leaving the search input', (await groups()).join(',') === 'Backlog,Create' &&
      (await active.innerText()).includes('Fix touch input') && await search.getAttribute('aria-activedescendant') === 'command-0' &&
      await search.evaluate(node => node === document.activeElement))
    await search.press('Control+]')
    check('Ctrl+] wraps to the next visible filter', await filter('All').getAttribute('aria-pressed') === 'true')
    await search.press('Control+[')
    check('Ctrl+[ wraps to the previous visible filter', await filter('Backlog').getAttribute('aria-pressed') === 'true')
    await search.press('Control+Alt+]')
    check('AltGr+] (Ctrl+Alt) does not change the filter', await filter('Backlog').getAttribute('aria-pressed') === 'true')
    await search.fill('qzzzz')
    check('active zero-hit filter stays visible with the empty message', await filterCount('Backlog') === '0' &&
      await filters.getByRole('button').count() === 1 && await menu.getByText('Nothing matches “qzzzz”.').isVisible())
    await search.fill('')
    await search.fill('606')
    check('clearing the query resets the filter and the active row', await filter('All').getAttribute('aria-pressed') === 'true' && (await active.innerText()).includes('Tether Bugs'))
    await page.screenshot({ path: path.join(SHOTS, 'search-linked-1280.png') })
    await search.press('Enter')
    await chat('%230').waitFor()
    check('Enter on 606 opens the Doing tab', !await menu.count())

    await page.setViewportSize({ width: 320, height: 640 })
    await page.keyboard.press('Control+KeyK')
    await search.fill('backlog')
    const result = label => menu.getByRole('option', { name: label })
    await result(/See all 51 in the backlog/).waitFor({ state: 'attached' })
    await result(/See all 51 on the work board/).waitFor({ state: 'attached' })
    check('counts include all Work and Backlog hits before the cap', await filterCount('Work') === '51' && await filterCount('Backlog') === '51' &&
      (await groups()).join(',') === 'Tabs,Commands,Work,Backlog,Create')
    check('all groups cap Work and Backlog at six hits each', await result(/^Backlog work \d/).count() === 6 && await result(/^Backlog fixture|^Fix touch input/).count() === 6)
    check('320px filter row wraps with no overflow and still shows the link hint', await filters.evaluate(node => {
      const buttons = [...node.children]
      return node.scrollWidth <= node.clientWidth && buttons.some(button => button.offsetTop !== buttons[0].offsetTop)
    }) && !(await overflow()) && await menu.getByText(/^Doing B606/).isVisible())
    await page.screenshot({ path: path.join(SHOTS, 'search-linked-320.png') })
    await filter('Work').click()
    check('Work filter shows up to 50 Work hits, See all, and Create', (await groups()).join(',') === 'Work,Create' &&
      await result(/^Backlog work \d/).count() === 50 && await result(/See all 51 on the work board/).count() === 1)
    await filter('Backlog').click()
    check('Backlog filter shows up to 50 Backlog hits, See all, and Create', (await groups()).join(',') === 'Backlog,Create' &&
      await result(/^Backlog fixture|^Fix touch input/).count() === 50 && await result(/See all 51 in the backlog/).count() === 1)
    await page.keyboard.press('Escape')
    await menu.waitFor({ state: 'detached' })
    await overlaysClosed(page)
    await checkDraftSaves(page, origin, check)
    await checkSaveReplays(page, origin, check)
    await checkCloseSaves(page, origin, check)
  } catch (error) {
    if (page) await page.screenshot({ path: path.join(SHOTS, 'error.png') }).catch(() => {})
    check('runner', false, error.message.split('\n')[0] + ' | ' + pageErrors.join('; '))
  } finally {
    check('no page errors', !pageErrors.length, pageErrors.join('; '))
    if (page) await page.close().catch(() => {})
    if (browser) await browser.close().catch(() => {})
    if (server) { server.closeAllConnections(); await new Promise(resolve => server.close(resolve)) }
    console.log(`backlog ui: ${failed ? 'FAIL' : 'PASS'}`)
    if (failed) process.exitCode = 1
  }
}

main()
