const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const origin = 'http://localhost:41080'
const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.json': 'application/json' }
const pane = { id: '%1', tmux_session: '$1', label: 'Build:0.0', area: '', agent: 'claude', dir: '/srv/build', state: 'Idle', writable: true, thread: 'build', approval: null }
const legacy = { id: 'legacy', name: 'Legacy group' }
const longName = 'W'.repeat(40)
const groups = [legacy, { id: 'research', name: 'Research' }, { id: 'long', name: longName }]
const state = { id: '123456789abc', name: 'Research', revision: 1, budget: 4000, budget_min: 1000, budget_max: 10000, usable_budget_max: 9000, instructions: '', pins: [], notes: [], preview: '', chars: 0, fixed_chars: 1000, folder: '/srv/research' }
const fixture = {
  'browser/agents': { enabled: false, agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  catalog: { commands: [], plugins: [], mcps: [], note: '' },
  footer: { observed: true, model: 'Opus', mode: 'default', notices: [] },
  subagents: { main: null, agents: [], tasks: [] },
  undo: { entries: [], next_undo: null, next_redo: null },
  'files/places': { pinned: [], sessions: [{ session: pane.id, name: 'Build', cwd: '/srv/build' }], home: '/srv/build' },
  'files/list': { path: '/srv/build', entries: [{ name: 'readme.txt', dir: false, kind: 'text', size: 10 }], truncated: false },
  'projects/project': { ...state, name: 'Build', session_name: 'Build' },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
  'projects/marks': { $1: { project: 'session-project', context: true, stale: [] } },
  'projects/backlog': { text: '' }, 'side-shells': { shells: [] }, 'codex-runs': { runs: [] },
  'areas/context': state, reminders: { reminders: [], deleted: [] },
}

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    const page = await browser.contexts()[0].newPage()
    page.setDefaultTimeout(8000)
    await page.setViewportSize({ width: 320, height: 640 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.addInitScript(() => {
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', voiceOff: true, uiUsage: false }))
    })
    const prefs = { groupBy: 'custom', groupOf: { $1: legacy.id }, groups }
    let version = 1
    let assignResult = { status: 409, json: { error: 'Server name check' } }
    let assignGate
    let saveGate
    const requests = []
    const pageErrors = []
    page.on('pageerror', error => pageErrors.push(error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        if (endpoint === 'sessions') return route.fulfill({ json: { sessions: [pane], default_thread: pane.thread } })
        if (endpoint === 'prefs') {
          const groupsRev = () => JSON.stringify([prefs.groups, prefs.groupBy])
          if (request.method() === 'POST') {
            const { changes, groupsRev: readRev } = request.postDataJSON()
            if (changes.groups) {
              requests.push({ endpoint, changes })
              await saveGate
              if (readRev !== groupsRev()) {
                return route.fulfill({ status: 409, json: { error: 'Groups changed.', prefs, version, groupsRev: groupsRev() } })
              }
            }
            Object.assign(prefs, changes)
            version++
          }
          return route.fulfill({ json: { prefs, version, groupsRev: groupsRev() } })
        }
        if (endpoint === 'areas/assign') {
          const body = request.postDataJSON()
          requests.push({ endpoint, body })
          await assignGate
          if (!assignResult) {
            pane.area = body.group || '-'
            return route.fulfill({ json: { ok: true } })
          }
          return route.fulfill(assignResult)
        }
        if (endpoint === 'chat') return route.fulfill({ json: { messages: [], state: 'Idle', thread: pane.thread, agent: pane.agent, writable: true, session: pane.id } })
        if (request.method() === 'POST' && !Object.hasOwn(fixture, endpoint)) throw new Error(`Unexpected write to ${endpoint}`)
        return route.fulfill({ json: fixture[endpoint] || {} })
      }
      const file = url.pathname === '/chat/' ? 'index.html' : url.pathname.slice('/chat/'.length)
      if (!url.pathname.startsWith('/chat/') || file === 'sw.js') return route.fulfill({ status: 404 })
      try { return await route.fulfill({ contentType: types[path.extname(file)] || 'application/octet-stream', body: await fs.readFile(path.join(dist, file)) }) }
      catch { return route.fulfill({ status: 404 }) }
    })

    await page.goto(`${origin}/chat/?session=%251`)
    const menu = page.locator('dialog[aria-labelledby="actions-title"]')
    const openActions = async () => {
      await page.getByRole('button', { name: /^Session, .* and keys$/ }).first().click().catch(async error => {
        if (process.env.DEBUG) console.error(pageErrors, await page.locator('body').innerText(), await page.locator('.crash-details pre').allTextContents())
        throw error
      })
      await page.getByRole('button', { name: 'Session options' }).click()
      await menu.waitFor()
    }
    const groupButton = name => menu.getByRole('button', { name: new RegExp(`^Group: ${name}`) })
    const choose = name => menu.getByRole('radio', { name, exact: true })
    await openActions()
    await menu.getByRole('button', { name: 'Session context…', exact: true }).waitFor()
    await groupButton(legacy.name).getByText('Not confirmed: no group context yet').waitFor()
    assert.equal(await menu.getByRole('button', { name: /^Group context:/ }).count(), 0)
    await groupButton(legacy.name).press('Enter')
    await choose(legacy.name).and(page.locator(':focus')).waitFor()
    assert.ok(await choose(longName).evaluate(node => node.scrollWidth <= node.clientWidth + 1))
    await menu.getByRole('button', { name: 'Back', exact: true }).press('Enter')
    await groupButton(legacy.name).and(page.locator(':focus')).waitFor()
    await groupButton(legacy.name).press('Enter')
    const pollName = async name => {
      pane.label = `${name}:0.0`
      await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
      await page.locator('.chat-title h1').getByText(name, { exact: true }).and(page.locator(':visible')).waitFor()
    }
    await pollName('Another session')
    await menu.getByRole('heading', { name: 'Build', exact: true }).waitFor()
    const assigning = page.waitForRequest(request => request.url().endsWith('/areas/assign'))
    let finishAssign
    assignGate = new Promise(resolve => { finishAssign = resolve })
    await choose('Research').press('Enter')
    await assigning
    await page.waitForFunction(() => [...document.querySelectorAll('dialog[open] [role=radio]')].every(node => node.disabled))
    assert.equal(await choose('Research').isDisabled(), true)
    assert.equal(await menu.getByRole('textbox', { name: 'New group name' }).isDisabled(), true)
    finishAssign()
    assignGate = undefined
    await menu.getByRole('alert').getByText('This session changed. Refresh and try again.').waitFor()
    assert.deepEqual(requests.pop(), { endpoint: 'areas/assign', body: { session: '$1', name: 'Build', group: 'research' } })
    await pollName('Build')

    assignResult = { status: 503, json: { error: 'Group service unavailable.' } }
    await choose('No group').click()
    await menu.getByRole('alert').getByText('Group service unavailable.').waitFor()
    assert.deepEqual(requests.pop(), { endpoint: 'areas/assign', body: { session: '$1', name: 'Build', group: '' } })

    assignResult = null
    // Simulate another device creating a group since the most recent poll.
    prefs.groups = [...prefs.groups, { id: 'other-device', name: 'Other device' },
      ...['Ideas', 'Work', 'Home', 'Archive'].map(name => ({ id: name.toLowerCase(), name }))]
    version++
    await menu.getByRole('textbox', { name: 'New group name' }).fill('Release prep')
    let finishSave
    saveGate = new Promise(resolve => { finishSave = resolve })
    const saving = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/prefs'))
    await menu.getByRole('button', { name: 'Add', exact: true }).click()
    await saving
    assert.equal(requests.some(item => item.endpoint === 'areas/assign'), false)
    prefs.groups = [...prefs.groups, { id: 'between', name: 'Between reads' }]
    version++
    finishSave()
    saveGate = undefined
    await menu.waitFor({ state: 'hidden' })
    const [stale, saved, assigned] = requests.splice(0)
    assert.equal(stale.changes.groups.some(group => group.id === 'between'), false)
    const created = saved.changes.groups.find(group => group.name === 'Release prep')
    assert.match(created.id, /^release-prep-[a-f0-9]{6}$/)
    assert.ok(saved.changes.groups.some(group => group.id === 'other-device'))
    assert.ok(saved.changes.groups.some(group => group.id === 'between'))
    assert.deepEqual(assigned, { endpoint: 'areas/assign', body: { session: '$1', name: 'Build', group: created.id } })
    assert.deepEqual(prefs.groupOf, { $1: 'legacy' })

    await openActions()
    const context = menu.getByRole('button', { name: 'Group context: Release prep', exact: true })
    await context.press('Enter')
    const sheet = page.getByRole('dialog', { name: 'Group context' })
    await sheet.getByRole('heading', { name: 'Member sessions' }).waitFor()
    await sheet.getByRole('button', { name: 'Close', exact: true }).click()
    await context.and(page.locator(':focus')).waitFor()
    await groupButton('Release prep').click()
    const search = menu.getByRole('searchbox', { name: 'Find a group' })
    await search.fill('prep release')
    await choose('Release prep').waitFor()
    assert.equal(await choose('Research').count(), 0)
    await search.press('ArrowDown')
    await choose('Release prep').and(page.locator(':focus')).waitFor()
    await choose('Release prep').press('Escape')
    await search.and(page.locator(':focus')).waitFor()
    assert.equal(await search.inputValue(), '')
    await search.fill('research')
    await choose('Research').waitFor()
    assert.equal(await choose('Release prep').count(), 0)
    await choose('No group').click()
    await menu.waitFor({ state: 'hidden' })
    await openActions()
    await menu.getByRole('button', { name: 'Add to group…' }).waitFor()
    assert.equal(await menu.getByRole('button', { name: /^Group context:/ }).count(), 0)
    assert.deepEqual(prefs.groupOf, { $1: 'legacy' })
    await page.keyboard.press('Escape')
    await menu.waitFor({ state: 'hidden' })
    await page.locator('.phone-tabbar').getByRole('button', { name: 'Files', exact: true }).click()
    await page.getByRole('button', { name: 'Actions for readme.txt', exact: true }).click()
    await page.getByRole('button', { name: 'Pin to Build session context', exact: true }).click()
    await page.getByRole('dialog', { name: 'Session context' }).getByText('Pin readme.txt?').waitFor()
    assert.deepEqual(pageErrors, [])
    console.log('Session actions: labels, long picker search, keyboard, pending controls, 409 and 503, save before assign, refresh, No group and focus return pass at 320 px')
    console.log('Files: Pin to Build session context opens the session context sheet')
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
