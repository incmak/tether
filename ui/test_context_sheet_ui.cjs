// Group, session and stack context sheets with a phase 1 API fixture. All writes stay in the page.
const assert = require('node:assert/strict')
const path = require('node:path')
const { getBrowser } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const origin = 'http://context-sheet.test'
const area = { id: 'release', name: 'Release' }
const unrelated = { id: 'docs', name: 'Docs' }
const stack = { id: 'g00000001', name: 'Checks', project: '111111111111' }
const groupParent = { ...area, kind: 'group', pid: '222222222222' }
const sessionParent = { id: '$1', name: 'ship', kind: 'session', pid: '333333333333' }
const state = (id, name, inherits) => ({ id, name, revision: 1, budget: 4000, budget_min: 1000, budget_max: 10000, usable_budget_max: 9000,
  instructions: '', pins: [], notes: [], preview: '', chars: 0, fixed_chars: 1000, folder: '/fixture/context', inherits })
const pane = (n, label, area, extra = {}) => ({
  id: `%${n}`, label, tmux_session: `$${n}`, area, pane_name: label, agent: 'claude', dir: '/fixture',
  state: 'Idle', writable: true, thread: `t${n}`, ...extra,
})
const sessionOnly = /^(Advisor decisions|Claude Code advisor|Autonomy level|Commit gate|Codex level)$/

async function main() {
  const browser = await getBrowser({ local: true })
  let page
  try {
    page = await browser.contexts()[0].newPage()
    const errors = [], assignments = [], saves = [], budgets = []
    let preferences = { prefs: { groupBy: 'custom', groups: [area, unrelated], groupOf: { $2: area.id, $3: area.id, $4: area.id } }, version: 1 }
    const panes = [
      pane(1, 'ship', area.id, { group: stack.id }), pane(2, 'legacy-a', ''), pane(3, 'legacy-b', ''), pane(4, 'explicit-none', '-'),
      pane(5, 'ship:0.1', area.id, { tmux_session: '$1' }),
    ]
    let unblock, failedLoad = true, failSecond = true
    let removed = false
    const pendingLoad = new Promise(resolve => { unblock = resolve })
    await page.setViewportSize({ width: 1280, height: 800 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    page.setDefaultTimeout(8000)
    page.on('pageerror', error => errors.push(error.message))
    if (process.env.DEBUG) page.on('console', message => { if (message.type() === 'error') console.error(message.text()) })
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      const endpoint = url.pathname.replace(/^\/mobile\/api\//, '')
      const json = (data, status = 200) => route.fulfill({ json: data, status })
      if (url.pathname.startsWith('/mobile/api/')) {
        if (endpoint.endsWith('stream')) return route.fulfill({ status: 204 })
        if (endpoint === 'prefs') return json(preferences)
        if (endpoint === 'sessions') return json({ sessions: panes, default_thread: 't1', groups: { $1: [stack] } })
        if (endpoint === 'chat') return json({ messages: [], busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1' })
        if (endpoint === 'areas/context') {
          assert.equal(request.method(), 'POST')
          assert.deepEqual(request.postDataJSON(), { group: area.id })
          if (failedLoad) {
            failedLoad = false
            await pendingLoad
            return json({ error: 'Group context is temporarily unavailable.' }, 503)
          }
          return json(state(groupParent.pid, area.name))
        }
        if (endpoint === 'areas/assign') {
          const body = request.postDataJSON()
          assignments.push(body)
          if (body.session === '$3' && failSecond) return json({ error: 'The name changed.' }, 409)
          panes.find(pane => pane.tmux_session === body.session).area = body.group
          return json({ ok: true })
        }
        if (endpoint === 'groups/context') return json(state(stack.project, stack.name, [groupParent, sessionParent]))
        if (endpoint === 'projects/project') return json(state(sessionParent.pid, sessionParent.name, [groupParent]))
        if (endpoint === 'projects/instructions') {
          const body = request.postDataJSON()
          saves.push(body)
          if (removed) return json({ code: 'context_removed', error: 'This group was removed. Close and reopen the sheet.' }, 409)
          return json({ ...state(body.project, body.session_name), instructions: body.text, revision: 2 })
        }
        if (endpoint === 'projects/budget') {
          const body = request.postDataJSON()
          budgets.push(body)
          return json({ ...state(body.project, body.session_name), instructions: saves[0].text, budget: body.chars, revision: 3 })
        }
        if (endpoint === 'projects/advisor-log') return json({ entries: [], keep: 200 })
        if (['codex-level', 'commit-gate', 'claude-advisor', 'autonomy'].includes(endpoint)) return json({ error: 'Test fixture' }, 503)
        if (request.method() !== 'GET' && endpoint !== 'ui-usage') throw new Error(`Unexpected write: ${endpoint}`)
        const fixture = {
          'projects/backlog': { text: '' }, 'projects/marks': { $1: { project: sessionParent.pid, revision: 2, context: true, stale: ['%1'] } },
          footer: { observed: true, model: 'Opus', mode: 'default', notices: [] }, 'side-shells': { shells: [] },
          'work/board': { revision: 1, projects: [], items: [], stages: [] }, reminders: { reminders: [], deleted: [] },
          'autonomy/review': { due: false, groups: [] }, 'browser/agents': { enabled: false, asks: [], agents: [] },
          'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
          'ui-usage': { gen: '' },
        }
        return endpoint in fixture ? json(fixture[endpoint]) : json({ error: 'Fixture route unused' }, 404)
      }
      if (!url.pathname.startsWith('/chat/') || url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404 })
      const file = url.pathname === '/chat/' ? path.join(dist, 'index.html') : path.resolve(dist, `.${url.pathname.slice(5)}`)
      assert.ok(file.startsWith(`${dist}${path.sep}`))
      return route.fulfill({ path: file })
    })
    await page.addInitScript(() => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ sideMode: 'sessions', voiceOff: true, voiceSound: false }))
    })
    await page.goto(`${origin}/chat/?session=%251`)
    const groupSheet = page.getByRole('dialog', { name: 'Group context' })
    const opener = page.getByRole('button', { name: 'Group actions: Release' })
    const groupItem = page.getByRole('button', { name: 'Group context…', exact: true })
    const openGroup = async () => {
      await opener.press('Enter').catch(async error => {
        if (process.env.DEBUG) console.error(errors, await page.locator('body').innerText())
        throw error
      })
      await groupItem.press('Enter')
      await groupSheet.waitFor()
    }
    const instruction = (sheet, kind) => sheet.getByRole('textbox', { name: `Instructions for every agent in this ${kind}` })
    const waitForFocus = button => button.and(page.locator(':focus')).waitFor()

    await openGroup()
    await groupSheet.getByText('Loading group context', { exact: true }).waitFor()
    unblock()
    await groupSheet.getByRole('alert').filter({ hasText: 'Group context is temporarily unavailable.' }).waitFor()
    await groupSheet.getByRole('button', { name: 'Retry' }).click()
    await groupSheet.getByText('This group has no context yet.', { exact: false }).waitFor()
    await groupSheet.getByText('Every session in this group gets this text before its own session context.').waitFor()
    const meter = groupSheet.getByRole('meter', { name: 'Project content size' })
    assert.equal(await meter.getAttribute('aria-valuemax'), '4000')
    assert.match(await meter.getAttribute('aria-valuetext'), /4,000 characters/)
    await groupSheet.getByText('Tether adds 1,000 characters of built-in guidance.', { exact: false }).waitFor()
    assert.equal(await groupSheet.getByRole('heading', { name: sessionOnly }).count(), 0)
    assert.deepEqual(await groupSheet.getByRole('listitem').allTextContents(), ['ship', 'legacy-a', 'legacy-b'])
    console.log('ok group loading, retry, empty state, confirmed and legacy lists')

    await groupSheet.getByRole('button', { name: 'Confirm all' }).click()
    await groupSheet.getByRole('alert').getByText('legacy-b: This session changed. Refresh and try again.').waitFor()
    const members = groupSheet.getByRole('heading', { name: 'Member sessions' }).locator('xpath=following-sibling::ul[1]')
    await members.getByText('legacy-a').waitFor()
    assert.deepEqual(assignments, [
      { session: '$2', name: 'legacy-a', group: area.id },
      { session: '$3', name: 'legacy-b', group: area.id },
    ])
    failSecond = false
    await groupSheet.getByRole('button', { name: 'Confirm all' }).press('Enter')
    await members.getByText('legacy-b').waitFor()
    assert.deepEqual(assignments[2], { session: '$3', name: 'legacy-b', group: area.id })
    assert.equal(await groupSheet.getByText('Shown here but not confirmed').count(), 0)
    await waitForFocus(groupSheet.getByRole('heading', { name: 'Member sessions' }))
    console.log('ok Confirm all checks each name, reports a partial failure, refreshes and retries remaining sessions')

    await instruction(groupSheet, 'group').fill('Ship safely.')
    await groupSheet.getByRole('button', { name: 'Save', exact: true }).click()
    await groupSheet.getByRole('button', { name: 'Save', exact: true }).waitFor()
    await groupSheet.getByText('This group has no context yet.', { exact: false }).waitFor({ state: 'detached' })
    assert.deepEqual(saves[0], { project: groupParent.pid, revision: 1, area: area.id, session_name: area.name, text: 'Ship safely.' })
    await groupSheet.getByText('This limit applies to the group’s instructions, pinned files, and notes in each member session.', { exact: false }).waitFor()
    await groupSheet.getByRole('button', { name: 'Content limit: 4,000 characters' }).press('Enter')
    await page.getByRole('option', { name: '2,000 characters', exact: true }).click()
    await groupSheet.getByRole('button', { name: 'Content limit: 2,000 characters' }).waitFor()
    assert.deepEqual(budgets, [{ project: groupParent.pid, revision: 2, area: area.id, session_name: area.name, chars: 2000 }])
    await page.keyboard.press('Escape')
    await groupSheet.waitFor({ state: 'detached' })
    await waitForFocus(groupItem)
    await page.keyboard.press('Escape')
    await waitForFocus(opener)
    console.log('ok group edits use group name and return focus to its menu opener')

    await page.locator('.group-row .group-tab').filter({ hasText: 'Checks' }).click({ button: 'right' })
    const stackItem = page.getByRole('button', { name: 'Stack context', exact: true })
    await stackItem.click()
    const stackSheet = page.getByRole('dialog', { name: 'Stack context' })
    const sessionLink = stackSheet.getByRole('button', { name: 'Inherits from session ship' })
    await sessionLink.waitFor()
    await stackSheet.getByRole('button', { name: 'Inherits from group Release' }).waitFor()
    assert.equal(await stackSheet.getByRole('heading', { name: sessionOnly }).count(), 0)
    await stackSheet.getByText('When these conflict, the closest wins: stack, then session, then group.').waitFor()
    await instruction(stackSheet, 'stack').fill('Check the release.')
    await stackSheet.getByRole('button', { name: 'Save', exact: true }).click()
    await stackSheet.getByText('Add instructions to give agents in this stack more context.').waitFor({ state: 'detached' })
    assert.deepEqual(saves[1], { project: stack.project, revision: 1, session_name: stack.name, session: '$1', stack: stack.id, text: 'Check the release.' })
    await sessionLink.press('Enter')
    const sessionSheet = page.getByRole('dialog', { name: 'Session context' })
    await sessionSheet.getByRole('status').filter({ hasText: 'Restart it to apply the change.' }).waitFor()
    assert.equal(await sessionSheet.locator('.project-stale').getByText('/clear', { exact: true }).count(), 0)
    const groupLink = sessionSheet.getByRole('button', { name: 'Inherits from group Release' })
    await groupLink.press('Enter')
    await groupSheet.waitFor()
    await page.keyboard.press('Escape')
    await groupSheet.waitFor({ state: 'detached' })
    await waitForFocus(groupLink)
    await page.keyboard.press('Escape')
    await sessionSheet.waitFor({ state: 'detached' })
    await waitForFocus(sessionLink)
    await page.keyboard.press('Escape')
    await stackSheet.waitFor({ state: 'detached' })
    await waitForFocus(stackItem)
    await page.keyboard.press('Escape')
    console.log('ok stack and session inheritance links keep their place and survive writes')

    await openGroup()
    await instruction(groupSheet, 'group').fill('Draft after remote removal.')
    removed = true
    await groupSheet.getByRole('button', { name: 'Save', exact: true }).click()
    await groupSheet.getByRole('alert').getByText('This group was removed. Close and reopen the sheet.').waitFor()
    assert.equal(await groupSheet.getByRole('button', { name: 'Reload', exact: true }).count(), 0)
    assert.equal(await instruction(groupSheet, 'group').inputValue(), 'Draft after remote removal.')
    preferences = { prefs: { ...preferences.prefs, groups: [unrelated] }, version: 2 }
    await page.evaluate(() => window.dispatchEvent(new Event('tether-prefs-pull')))
    await groupSheet.waitFor({ state: 'detached' })
    assert.equal(await opener.count(), 0)
    assert.deepEqual(errors, [])
    console.log('ok remote group removal closes its sheet without page errors')
  } finally {
    await page?.close()
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
