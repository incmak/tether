// Group actions and organization against a built UI. Every API write stays in the browser fixture.
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const origin = 'http://localhost:41079'
const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
const pane = (id, name, area) => ({ id: `%${id}`, tmux_session: `$${id}`, label: name, area, agent: 'claude', dir: '/srv/test', state: 'Idle', writable: true, thread: `t${id}`, approval: null })
const panes = [pane(1, 'Alpha', 'tether'), pane(2, 'Beta', 'tether'), pane(3, 'Legacy', ''), pane(4, 'Delta', '-')]
const legacy = { $3: 'tether', $9: 'tether' }
let prefs = { groups: [{ id: 'tether', name: 'Tether' }, { id: 'work', name: 'Work' }], groupBy: 'custom', groupOf: legacy }
let version = 1
let rejectBeta = false
let archiveFailure = ''
const writes = []
const reads = []
const fixture = {
  chat: { messages: [], busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus', mode: 'default', notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  usage: { claude: null, codex: null }, 'work/board': { projects: [], items: [] },
}

async function main() {
  const browser = await getBrowser({ local: true })
  let page
  try {
    page = await browser.contexts()[0].newPage()
    page.setDefaultTimeout(7000)
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.setViewportSize({ width: 1280, height: 860 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      const endpoint = url.pathname.match(/^\/mobile\/api\/(.*)/)?.[1]
      if (endpoint) {
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        if (endpoint === 'prefs') {
          const groupsRev = () => JSON.stringify([prefs.groups, prefs.groupBy])
          if (request.method() === 'POST') {
            const { changes, groupsRev: readRev } = request.postDataJSON()
            if (changes.groups) assert.equal(readRev, groupsRev())
            writes.push({ endpoint, changes })
            prefs = { ...prefs, ...changes }; version++
          } else reads.push(endpoint)
          return route.fulfill({ json: { prefs, version, groupsRev: groupsRev() } })
        }
        if (endpoint === 'sessions') {
          reads.push(endpoint)
          return route.fulfill({ json: { sessions: panes, default_thread: 't1' } })
        }
        if (endpoint === 'suggest-groups') return route.fulfill({ json: { source: 'folder', groups: [{ name: 'work', sessions: ['$1', '$2'] }, { name: 'New group', sessions: ['$4'] }] } })
        if (endpoint === 'areas/assign') {
          const body = request.postDataJSON()
          writes.push({ endpoint, ...body })
          const match = panes.find(item => item.tmux_session === body.session)
          if (!match || match.label !== body.name) return route.fulfill({ status: 409, json: { error: 'Name changed.' } })
          if (body.group && !prefs.groups.some(group => group.id === body.group)) return route.fulfill({ status: 400, json: { error: 'Choose a group.' } })
          match.area = body.group || '-'
          return route.fulfill({ json: { ok: true } })
        }
        if (endpoint === 'areas/remove') {
          const body = request.postDataJSON()
          writes.push({ endpoint, ...body })
          reads.length = 0
          const failed = []
          for (const member of body.members) {
            const match = panes.find(item => item.tmux_session === member.session)
            if (!match || match.label !== member.name || (rejectBeta && member.session === '$2')) {
              failed.push({ session: member.session, error: 'The session name changed. Refresh the list and try again.' })
            } else if (match.area === body.group) match.area = '-'
          }
          if (failed.length) return route.fulfill({ json: { ok: false, failed } })
          prefs = { ...prefs, groups: prefs.groups.filter(group => group.id !== body.group) }; version++
          if (archiveFailure) return route.fulfill({ json: { ok: false, error: 'archive_failed', path: archiveFailure } })
          return route.fulfill({ json: { ok: true, failed } })
        }
        return route.fulfill({ json: endpoint.startsWith('chat') ? fixture.chat : fixture[endpoint] || {} })
      }
      if (!url.pathname.startsWith('/chat/') || url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404 })
      const file = url.pathname === '/chat/' ? path.join(dist, 'index.html') : path.resolve(dist, '.' + url.pathname.slice('/chat'.length))
      if (!file.startsWith(dist + path.sep)) return route.fulfill({ status: 404 })
      try { return await route.fulfill({ body: await fs.readFile(file), contentType: types[path.extname(file)] || 'application/octet-stream' }) }
      catch { return route.fulfill({ status: 404 }) }
    })
    await page.addInitScript(() => {
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ voiceOff: true, voiceSound: false, selected: '%1', sideMode: 'sessions' }))
      // Give each new sidebar group a deterministic suffix for the re-creation check.
      const random = window.crypto.getRandomValues.bind(window.crypto)
      let suffix = 0
      window.crypto.getRandomValues = values => values instanceof Uint8Array && values.length === 3 ? values.fill(++suffix) : random(values)
    })
    await page.goto(`${origin}/chat/?session=%251`)
    const sidebar = page.locator('.sidebar:visible')
    const open = name => sidebar.getByRole('button', { name: `Group actions: ${name}`, exact: true })
    const menu = page.locator('dialog.group-actions-sheet[open]').filter({ has: page.locator('#group-actions-title') })
    const action = name => menu.getByRole('button', { name, exact: true })
    const heading = id => sidebar.locator(`.group-head[data-session-group="${id}"]`)
    const assignments = () => writes.filter(write => write.endpoint === 'areas/assign').map(({ endpoint, ...rest }) => rest)
    const gone = () => menu.waitFor({ state: 'detached' })

    await heading('tether').click({ button: 'right' })
    await action('Group context…').waitFor()
    assert.equal(await action('Move up').isDisabled(), true)
    await page.keyboard.press('Escape')
    await gone()
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Group actions: Tether')
    console.log('ok heading right-click opens the group menu and Escape returns focus')

    await open('Tether').click()
    await action('Rename group').click()
    await action('Cancel').press('Enter')
    await action('Rename group').and(page.locator(':focus')).waitFor()
    await action('Rename group').press('Enter')
    const input = menu.getByRole('textbox', { name: 'New name' })
    await input.fill('work')
    await input.press('Enter')
    await menu.getByRole('alert').filter({ hasText: 'A group named “work” already exists.' }).waitFor()
    await input.fill('x'.repeat(41))
    await input.press('Enter')
    await menu.getByRole('alert').filter({ hasText: 'Enter a group name of 1 to 40 characters.' }).waitFor()
    assert.equal(writes.filter(write => write.changes?.groups).length, 0)
    await input.fill('Tether tools')
    await input.press('Enter')
    await gone()
    await open('Tether tools').waitFor()
    assert.deepEqual(prefs.groups[0], { id: 'tether', name: 'Tether tools' })
    assert.equal(panes[0].area, 'tether')
    console.log('ok rename rejects two invalid names and preserves the group id and membership')

    await open('Tether tools').focus()
    await page.keyboard.press('Enter')
    await action('Move down').focus()
    await page.keyboard.press('Enter')
    // The menu stays open; at the end of the list focus moves to the button that still works.
    await action('Move up').and(page.locator(':focus')).waitFor()
    assert.deepEqual(prefs.groups.map(group => group.id), ['work', 'tether'])
    assert.equal(await action('Move down').isDisabled(), true)
    await page.keyboard.press('Enter')
    await action('Move down').and(page.locator(':focus')).waitFor()
    assert.deepEqual(prefs.groups.map(group => group.id), ['tether', 'work'])
    await page.keyboard.press('Escape')
    await gone()
    console.log('ok Move down and Move up keep the menu open, keep focus and save the group order')

    await open('Tether tools').click()
    const beforeRemoval = writes.length
    await action('Remove group').click()
    const warning = menu.getByRole('alertdialog')
    // Alpha and Beta are confirmed; Legacy shows under the group too, so the count matches what the user sees.
    await warning.getByText(/Its 3 sessions go to No group.*The context goes to the archive folder/).waitFor()
    await action('Cancel').click()
    assert.equal(writes.length, beforeRemoval)
    await action('Remove group').click()
    rejectBeta = true
    await action('Remove group').click()
    const failure = menu.getByRole('alert')
    await failure.filter({ hasText: 'Beta: The session name changed. Refresh the list and try again.' }).waitFor()
    const beta = { session: '$2', name: 'Beta' }
    const removal = members => ({ endpoint: 'areas/remove', group: 'tether', members })
    const first = removal([{ session: '$1', name: 'Alpha' }, beta])
    assert.deepEqual(writes.slice(beforeRemoval), [first])
    assert.ok(reads.includes('prefs') && reads.includes('sessions'))
    assert.equal(prefs.groups.some(group => group.id === 'tether'), true)
    assert.equal(panes[2].area, '')
    rejectBeta = false
    await action('Remove group').click()
    await gone()
    await heading('tether').waitFor({ state: 'detached' })
    assert.deepEqual(writes.slice(beforeRemoval), [first, removal([beta])])
    assert.ok(reads.includes('prefs'))
    assert.deepEqual(prefs.groups, [{ id: 'work', name: 'Work' }])
    assert.deepEqual(prefs.groupOf, legacy)
    console.log('ok confirmed removal calls areas/remove, refreshes both lists, and shows named failures for retry')

    writes.length = 0
    const organize = page.locator('dialog[aria-labelledby="organize-title"][open]')
    async function suggest() {
      await sidebar.getByRole('button', { name: 'Organize sessions' }).click()
      await organize.getByRole('button', { name: 'Suggest groups', exact: true }).click()
      await organize.getByRole('button', { name: 'Apply groups' }).click()
      await organize.waitFor({ state: 'detached' })
    }
    await suggest()
    assert.deepEqual(prefs.groups[0], { id: 'work', name: 'Work' })
    const newId = prefs.groups[1].id
    assert.match(newId, /^new-group-[0-9a-f]{6}$/)
    assert.deepEqual(prefs.groupOf, legacy)
    assert.equal(writes[0].endpoint, 'prefs')
    assert.deepEqual(assignments(), [{ session: '$1', name: 'Alpha', group: 'work' }, { session: '$2', name: 'Beta', group: 'work' }, { session: '$4', name: 'Delta', group: newId }])
    console.log('ok suggestions save groups first, reuse a case-insensitive match, and assign by session name')

    archiveFailure = `/fixture/${'long-folder/'.repeat(22)}projects/abcdef123456`
    await open('New group').click()
    await action('Remove group').click()
    await action('Remove group').click()
    await gone()
    await heading(newId).waitFor({ state: 'detached' })
    const archiveAlert = page.getByRole('alertdialog', { name: 'Context folder' })
    await archiveAlert.getByText(`Group removed, but its context folder could not be archived. It is still at ${archiveFailure}.`, { exact: true }).waitFor()
    const closeArchive = archiveAlert.getByRole('button', { name: 'Close' })
    await closeArchive.and(page.locator(':focus')).waitFor()
    await closeArchive.press('Enter')
    await archiveAlert.waitFor({ state: 'detached' })
    assert.equal(panes[3].area, '-')
    archiveFailure = ''
    console.log('ok a failed archive shows the retained path after the removed group menu closes')
    await suggest()
    assert.match(prefs.groups[1].id, /^new-group-[0-9a-f]{6}$/)
    assert.notEqual(prefs.groups[1].id, newId)
    assert.deepEqual(errors, [])
    console.log('ok a group re-created with the same name gets a new id')
  } finally {
    await page?.close()
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
