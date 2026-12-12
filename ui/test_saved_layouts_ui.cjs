// B1211: save a desktop layout under a name, find it in ⌘K and the Layout menu, open it from another layout
// (Back returns), see which tabs are closed, rename, update, delete with Undo, and replace a taken name.
// Serve the build in ui/dist (or DIST) through request routes. Every API request uses fixtures; the saved-layouts
// store below keeps state like server/saved_layouts.py. WIDTH=320 checks that the phone neither shows nor loads them.
const { strict: assert } = require('node:assert')
const path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const origin = 'http://127.0.0.1:5143'
const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const names = { $a: 'Session A', $b: 'Session B', $c: 'Session C' }
const panes = [['Alpha', '$a'], ['Beta', '$a'], ['Gamma', '$a'], ['Delta', '$b'], ['Zeta', '$c']].map(([name, session], i) => ({ id: `%${i + 1}`, tmux_session: session,
  label: names[session], pane_name: name, agent: 'claude', state: 'Idle', dir: '/srv/fixture', thread: `thread-${i}`, writable: true }))

// A saved layout whose second tab is closed: its chat is in no live pane.
const closedLayout = { id: 'c0c0c0c0c0c0', name: 'Old pair', created: 1, updated: 1, used: 1,
  snap: { desk: '$a', selected: '%2', count: 2, stack: false, panes: ['%2', '%9'], focus: 0 },
  tabs: [{ pane: '%2', name: 'Beta', dir: '/srv/fixture', thread: 'thread-1', session: '$a', agent: 'claude' },
    { pane: '%9', name: 'Omega', dir: '/srv/gone', thread: 'thread-gone', session: '$a', agent: 'claude' }] }

function savedStore() {
  let layouts = [closedLayout], next = 1
  const posts = []
  const sorted = () => [...layouts].sort((a, b) => Math.max(b.used, b.updated) - Math.max(a.used, a.updated))
  const clash = (name, other) => layouts.find(item => item.name.toLowerCase() === name.toLowerCase() && item.id !== other)
  const post = (action, body) => {
    posts.push({ action, body })
    const now = 10 + posts.length
    const find = () => layouts.find(item => item.id === body.id)
    let layout
    if (action === 'save') {
      const same = clash(body.name)
      if (same && same.id !== body.replace) return { status: 409, json: { error: 'A saved layout is already named that.', existing: same.id } }
      if (body.replace && !same) return { status: 409, json: { error: 'The layout to replace was renamed or deleted. Save it again.' } }
      if (body.replace) { layout = { ...layouts.find(item => item.id === body.replace), name: body.name, snap: body.snap, tabs: body.tabs, updated: now }; layouts = layouts.map(item => item.id === layout.id ? layout : item) }
      else { layout = { id: `a${String(next++).padStart(11, '0')}`, name: body.name, snap: body.snap, tabs: body.tabs, created: now, updated: now, used: now }; layouts.push(layout) }
    } else if (action === 'restore') {
      layout = body.layout
      layouts = [...layouts.filter(item => item.id !== layout.id), layout]
    } else {
      layout = find()
      if (!layout) return { status: 404, json: { error: 'That saved layout is gone.' } }
      if (action === 'delete') layouts = layouts.filter(item => item.id !== layout.id)
      else {
        layout = { ...layout, ...action === 'rename' ? { name: body.name, updated: now } : action === 'update' ? { snap: body.snap, tabs: body.tabs, updated: now } : { used: now } }
        layouts = layouts.map(item => item.id === layout.id ? layout : item)
      }
    }
    return { status: 200, json: { layouts: sorted(), layout } }
  }
  // Another device changes the list behind the page's back.
  const elsewhere = change => { layouts = change(layouts) }
  return { list: () => ({ layouts: sorted() }), post, posts, all: () => layouts, elsewhere }
}

async function main() {
  const browser = await getBrowser()
  const width = Number(process.env.WIDTH || 1280)
  const context = await browser.newContext({ viewport: { width, height: 900 }, serviceWorkers: 'block' })
  const saved = savedStore()
  let savedGets = 0
  try {
    const page = await context.newPage(), errors = []
    page.setDefaultTimeout(15000)
    page.on('pageerror', error => errors.push(error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore()
    await page.route('**/*', route => {
      const request = route.request(), url = new URL(request.url())
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.includes('/api/')) {
        const endpoint = url.pathname.split('/api/')[1]
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
        if (endpoint === 'saved-layouts') { savedGets++; return route.fulfill({ json: saved.list() }) }
        if (endpoint.startsWith('saved-layouts/')) { const answer = saved.post(endpoint.slice('saved-layouts/'.length), request.postDataJSON()); return route.fulfill(answer) }
        if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        const pane = panes.find(item => item.id === url.searchParams.get('session')) || panes[0]
        const fixtures = {
          'autonomy/review': emptyApiFixtures['autonomy/review'], reminders: emptyApiFixtures.reminders, undo: emptyApiFixtures.undo,
          sessions: { sessions: panes, default_thread: panes[0].thread },
          chat: { messages: [], earlier: 0, limit: 40, session: pane.id, thread: pane.thread, agent: pane.agent, state: 'Idle', writable: true },
          footer: { observed: true }, host: { name: 'Fixture' },
          'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
          catalog: { commands: [], plugins: [], mcp: [] }, usage: { claude: null, codex: null },
          subagents: { main: {}, agents: [], tasks: [] }, 'codex-runs': { runs: [] },
          'browser/agents': { enabled: false, agents: [], asks: [] },
          'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
          'work/board': { revision: 1, projects: [], items: [], stages: [] },
        }
        return route.fulfill({ json: fixtures[endpoint] || {} })
      }
      if (url.origin === origin && url.pathname.startsWith('/chat/') && request.method() === 'GET') {
        const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
        if (file !== path.join(DIST, 'index.html') && !file.startsWith(DIST + path.sep)) return route.fulfill({ status: 404, body: '' })
        return route.fulfill({ path: file, headers: { 'Cache-Control': 'no-store' } }).catch(() => route.fulfill({ status: 404, body: '' }))
      }
      return route.abort('blockedbyclient')
    })
    await page.addInitScript(() => {
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      if (!sessionStorage.getItem('seeded')) {
        sessionStorage.setItem('seeded', '1')
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%4', voiceOff: true, voiceSound: false, sideMode: 'sessions',
          layout: { desktop: { sidebar: true, inbox: false }, active: '$a', desks: { $a: { count: 3, panes: ['%1', '%4', '%3'], guests: ['%4'], focus: 1 } } } }))
      }
      navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
    })
    await page.goto(`${origin}/chat/?session=%254`, { waitUntil: 'domcontentloaded', timeout: 45000 })

    if (width < 900) {
      // The phone has no desktop layouts: no Layout menu, no command, no request.
      await page.getByRole('heading', { name: 'Delta' }).first().waitFor()
      await page.waitForTimeout(500)
      assert.equal(savedGets, 0, 'the phone does not load saved layouts')
      assert.equal(await page.getByText('Saved layouts').count(), 0)
      assert.deepEqual(errors, [])
      console.log(`ok ${width} px: no saved layouts on the phone`)
      return
    }

    await page.locator('.slot').nth(2).waitFor()
    const labels = () => page.evaluate(() => [...document.querySelectorAll('.slot:not([hidden]) .chat-header h1')].map(el => el.innerText).join('|'))
    const settle = async want => { await page.waitForFunction(want => [...document.querySelectorAll('.slot:not([hidden]) .chat-header h1')].map(el => el.innerText).join('|') === want, want, { timeout: 5000 }).catch(() => {}); assert.equal(await labels(), want) }
    const notice = async text => { await page.getByText(text, { exact: false }).first().waitFor({ timeout: 5000 }) }
    await settle('Alpha|Delta|Gamma')
    const layoutMenu = () => page.getByRole('button', { name: /^Layout/ }).first().click()
    const sheet = page.locator('dialog.saved-layouts-sheet')

    // 1. Save from the Layout menu. The name field has the focus and suggests the tab names.
    await layoutMenu()
    await page.getByRole('button', { name: 'Save this layout…' }).click()
    await sheet.waitFor()
    const nameField = sheet.getByLabel('Save this layout as')
    assert.equal(await nameField.inputValue(), 'Alpha · Delta · Gamma')
    assert.equal(await nameField.evaluate(el => el === document.activeElement), true, 'the name field has the focus')
    await nameField.fill('Trio')
    await sheet.getByRole('button', { name: 'Save', exact: true }).click()
    await sheet.getByText('Saved “Trio”.').waitFor()
    const first = saved.posts.find(item => item.action === 'save')
    assert.deepEqual(first.body.snap.panes, ['%1', '%4', '%3'])
    assert.deepEqual(first.body.tabs.map(tab => tab.name), ['Alpha', 'Delta', 'Gamma'])
    await sheet.getByRole('button', { name: /^Open Trio/ }).waitFor()
    console.log('ok save from the Layout menu with a suggested name')

    // 2. A taken name (any case) asks before it replaces.
    await nameField.fill('trio')
    await sheet.getByRole('button', { name: 'Save', exact: true }).click()
    await sheet.getByText('A saved layout is already named “Trio”.').waitFor()
    await sheet.getByRole('button', { name: 'Change the name' }).click()
    assert.equal(saved.all().length, 2, 'no layout saved over without a yes')
    await page.keyboard.press('Escape')
    await sheet.waitFor({ state: 'detached' })
    console.log('ok a taken name asks before it replaces')

    // 3. Another layout, then ⌘K "trio": the saved layout comes back. Back returns to the layout before it.
    await page.locator('.sidebar-inner').getByText('Session C', { exact: true }).first().click()
    await settle('Zeta')
    await page.keyboard.press('Control+k')
    const search = page.getByRole('combobox')
    await search.fill('trio')
    const row = page.locator('.command-row').filter({ hasText: 'Trio' }).first()
    await row.waitFor()
    assert.match(await row.innerText(), /Alpha, Delta, Gamma/)
    await page.keyboard.press('Enter')
    await settle('Alpha|Delta|Gamma')
    await notice('Opened “Trio”.')
    assert.ok(saved.posts.some(item => item.action === 'opened'), 'opening marks the layout as used')
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await settle('Zeta')
    // A tab name finds the layout too.
    await page.keyboard.press('Control+k')
    await search.fill('gamma')
    await page.locator('.command-row').filter({ hasText: 'Trio' }).first().waitFor()
    await page.keyboard.press('Escape')
    console.log('ok ⌘K finds and opens the layout; Back returns')

    // 4. A layout with a closed tab opens with the rest and says which tab is closed.
    await layoutMenu()
    await page.getByRole('button', { name: 'Old pair' }).click()
    await settle('Beta')
    await notice('Opened “Old pair” with 1 of 2 tabs. Omega is closed.')
    console.log('ok a closed tab drops out and the notice names it')

    // 5. Manage: rename, update to the layout on screen, delete and Undo.
    await layoutMenu()
    await page.getByRole('button', { name: 'Manage saved layouts…' }).click()
    await sheet.waitFor()
    await sheet.getByRole('button', { name: 'Rename Trio' }).click()
    const rename = sheet.getByLabel('Rename “Trio”')
    await rename.fill('Old pair')
    await sheet.getByText('“Old pair” is taken.').waitFor()
    await rename.fill('Review trio')
    await rename.press('Enter')
    await sheet.getByRole('button', { name: /^Open Review trio/ }).waitFor()
    await sheet.getByRole('button', { name: 'Update Review trio to the layout on screen' }).click()
    await sheet.getByText('Updated “Review trio” to this layout.').waitFor()
    assert.deepEqual(saved.all().find(item => item.name === 'Review trio').snap.panes, ['%2'])
    await sheet.getByRole('button', { name: 'Undo' }).click()
    await sheet.getByRole('button', { name: /^Open Review trio: 3 of 3/ }).waitFor()
    await sheet.getByRole('button', { name: 'Delete Old pair' }).click()
    await sheet.getByText('Deleted “Old pair”.').waitFor()
    assert.equal(saved.all().some(item => item.name === 'Old pair'), false)
    await sheet.getByRole('button', { name: 'Undo' }).click()
    await sheet.getByRole('button', { name: /^Open Old pair/ }).waitFor()
    console.log('ok rename, update, delete and Undo')

    // 6. Replace on purpose: the same id gets the layout on screen.
    await nameField.fill('review TRIO')
    await sheet.getByRole('button', { name: 'Save', exact: true }).click()
    await sheet.getByRole('button', { name: 'Replace it' }).click()
    await sheet.getByText('Replaced “Review trio”.').waitFor()
    assert.equal(saved.all().length, 2)
    assert.deepEqual(saved.all().find(item => item.name.toLowerCase() === 'review trio').snap.panes, ['%2'])
    // Undo gives the old layout back under its old name.
    await sheet.getByRole('button', { name: 'Undo' }).click()
    await sheet.getByRole('button', { name: /^Open Review trio: 3 of 3/ }).waitFor()
    assert.equal(saved.all().find(item => item.name.toLowerCase() === 'review trio').name, 'Review trio')
    console.log('ok replace a taken name on purpose; Undo restores its name')

    // 7. Another device saved the same name first: the page asks about that layout, not silently nothing.
    saved.elsewhere(list => [...list, { ...closedLayout, id: 'e1e1e1e1e1e1', name: 'Desk', used: 99 }])
    await nameField.fill('desk')
    await sheet.getByRole('button', { name: 'Save', exact: true }).click()
    await sheet.getByText('A saved layout is already named “Desk”.').waitFor()
    // The layout to replace was renamed on another device: the page says why.
    saved.elsewhere(list => list.map(item => item.id === 'e1e1e1e1e1e1' ? { ...item, name: 'Desk 2' } : item))
    await sheet.getByRole('button', { name: 'Replace it' }).click()
    await sheet.getByText('The layout to replace was renamed or deleted. Save it again.').waitFor()
    assert.equal(saved.all().find(item => item.id === 'e1e1e1e1e1e1').name, 'Desk 2')
    console.log('ok a save that loses to another device asks or says why')

    // Open from the sheet closes it and shows the layout.
    await sheet.getByRole('button', { name: /^Open Old pair/ }).click()
    await sheet.waitFor({ state: 'detached' })
    console.log('ok open from the sheet')

    assert.deepEqual(errors, [])
  } finally {
    await context.close()
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
