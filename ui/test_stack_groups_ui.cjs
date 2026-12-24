// Exercise stacks in the real app. All sessions and writes belong to the fixture.
const assert = require('node:assert/strict')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const ORIGIN = 'http://stack-groups.test'
const WIDE = { width: 1366, height: 768 }
const NOW = 1796045400
const MESSAGE = 'The stack fixture is ready.'
const ATTENTION_STACK = 'Factory and coordinator'
const EMPTY_STACK = 'Tether UI fixes'
const GROUPS = [
  { id: 'primary', name: 'Parent of all', project: '' },
  { id: 'factory', name: ATTENTION_STACK, project: '' },
  { id: 'checks', name: EMPTY_STACK, project: '' },
]
const TITLES = ['Compact layout', 'Outbox', 'Release check', 'Rail fixes']
const FROM_NAME = 'Plan the compact desktop layout and compare it with the tablet'
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.woff2': 'font/woff2', '.svg': 'image/svg+xml' }
const pane = (id, name, fields = {}) => ({
  id: `%${id}`, tmux_session: '$1', label: `Project:0.${id}`, pane_name: name,
  thread: `fixture-${id}`, state: 'Idle', agent: 'claude', dir: '/work', writable: true, ...fields,
})

function readableSessions(count, bothChips, workspace = false) {
  const sessions = [], groups = {}
  for (let slot = 0; slot < count; slot++) {
    const session = `$${slot + 1}`, base = slot * 100
    groups[session] = [{ ...GROUPS[0], color: 'green' }, ...GROUPS.slice(1)]
    const task = (id, name, fields = {}) => pane(base + id, name, {
      tmux_session: session, label: `Readable stacks ${slot + 1}:0.${id}`, group: 'primary', ...fields,
    })
    const from = { pane: '%999', name: FROM_NAME, live: false }
    sessions.push(
      task(2, 'Fix redundant status badges', { ...(bothChips ? { from } : {}), pane_icon: 'terminal' }),
      task(3, 'Fix chat history paging', { state: 'Working', pane_icon: 'git-branch' }),
      task(1, 'Lead integration reviews', { coordinator: 'all', pane_icon: 'bot' }),
      task(4, 'Review decision record', { role: 'advisor', state: 'Working', pane_icon: 'list-checks' }),
      task(5, 'Confirm viewport widths', { from }),
      task(6, '', { agent: 'codex' }),
      task(7, 'Loose notes', { group: '' }),
      task(8, 'Factory results', { group: 'factory' }),
      task(9, 'Run layout checks', { group: 'checks' }),
      task(10, 'Verify badge contrast', { task: `%${base + 2}` }),
    )
    if (workspace) sessions.push(
      task(11, 'Check browser navigation', { group: 'primary' }),
      task(12, 'Factory review queue', { group: 'factory', state: 'Approval' }),
      task(13, 'Coordinator inbox audit', { group: 'factory', state: 'Working' }),
      task(14, 'Validate laptop tool rows', { group: 'checks' }),
      task(15, 'Measure inactive tab widths', { group: 'checks', from }),
      task(16, 'Read the build output', { group: '', agent: 'codex' }),
      task(17, 'Update the release notes', { group: '' }),
    )
  }
  return { sessions, groups }
}

async function mockStacks(page, { count = 1, theme, titles = TITLES, rejectColor = false, openStacks = [], extraStacks = 0, onlyPrimary = false, readable, twoLoose = false, sidebar = false, otherSession = false, extraPlanningTabs = [], prefsOverrides = {}, chatLines = 0 } = {}) {
  const session = titles.map((name, index) => pane(index + 1, name, { group: 'primary' }))
  if (!onlyPrimary) {
    session.push(
      pane(8, 'Loose notes', { finished: NOW - 20 }),
      pane(9, 'Factory results', { group: 'factory', state: 'Approval' }),
      pane(10, 'Stack context', { group: 'factory', state: 'Working' }),
    )
  }
  if (twoLoose) session.push(pane(11, 'Spare terminal'))
  let groups = structuredClone(onlyPrimary ? GROUPS.slice(0, 1) : GROUPS)
  let unstackedAt
  for (let index = 1; index <= extraStacks; index++) {
    groups.push({ id: `support-${index}`, name: `Support queue ${index}`, project: '' })
  }
  const desktop = { count, sidebar, inbox: false, panes: session.slice(0, count).map(item => item.id) }
  if (readable === 'workspace') {
    desktop.panes = Array.from({ length: count }, (_, slot) => `%${slot + 1}`)
  } else if (readable) {
    desktop.panes = Array.from({ length: count }, (_, slot) => `%${slot * 100 + 1}`)
  }
  if (readable) desktop.guests = desktop.panes.slice(1)
  const preferences = {
    selected: '%1', theme, voiceOff: false, voiceSound: false, sideMode: 'sessions', recentStrip: false,
    layout: { desktop }, ...prefsOverrides,
  }
  const prefs = prefsStore({ prefs: preferences })
  const actions = []
  const createdTabs = []
  const opened = [openStacks]
  const sessionsData = () => {
    if (readable === 'workspace') {
      const data = readableSessions(1, true, true)
      if (otherSession) data.sessions.push(pane(201, 'Draft the weekly plan', { tmux_session: '$20', label: 'Planning:0.0', pane_icon: 'calendar' }))
      extraPlanningTabs.forEach((title, index) => {
        data.sessions.push(pane(202 + index, title, { tmux_session: '$20', label: `Planning:0.${index + 1}` }))
      })
      data.sessions.push(...createdTabs)
      return data
    }
    if (readable) return readableSessions(count, readable === 'both-chips')
    return { sessions: session, groups: { $1: groups }, unstacked_at: { $1: unstackedAt } }
  }
  await page.addInitScript(({ preferences, now, opened }) => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    if (!localStorage.getItem('tmux-chat.prefs.v1')) localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(preferences))
    localStorage.setItem('tether.backlog.seen', '1')
    if (localStorage.getItem('tether.tablet.sessions-panel') === null) localStorage.setItem('tether.tablet.sessions-panel', 'closed')
    opened.forEach((ids, slot) => {
      const key = `tether.openStacks.$${slot + 1}`
      if (ids.length && localStorage.getItem(key) === null) localStorage.setItem(key, JSON.stringify(ids))
    })
    Date.now = () => now * 1000
    if (navigator.connection) Object.defineProperty(navigator.connection, 'saveData', { value: true })
  }, { preferences, now: NOW, opened })
  await page.route('**/mobile/api/**', route => {
    const request = route.request()
    const url = new URL(request.url())
    const endpoint = url.pathname.slice('/mobile/api/'.length)
    const json = body => route.fulfill({ json: body })
    switch (endpoint) {
      case 'stream': return route.fulfill({ status: 204 })
      case 'sessions': return json({ ...sessionsData(), default_thread: `fixture-${preferences.selected.slice(1)}` })
      case 'prefs': return json(request.method() === 'POST' ? prefs.post(request.postDataJSON()) : prefs.get())
      case 'layouts': return json({ layouts: [], errors: [] })
      case 'host': return json({ name: 'Fixture' })
      case 'footer': return json({ observed: true, model: 'Opus', notices: [], mode: 'auto', context: { percent: 13 } })
      case 'subagents': return json({ main: null, agents: [], tasks: [] })
      case 'codex-runs': return json({ running: 0, runs: [] })
      case 'browser/agents': return json({ enabled: true, available: true, agents: [], asks: [] })
      case 'browser/tabs': return json({ tabs: [] })
      case 'browser/signed/access': return json({ browser: 'signed', requests: [], grants: [], ended: [] })
      case 'side-shells': return json({ shells: [] })
      case 'files/list': return json({ path: url.searchParams.get('path') || '~', entries: [], truncated: false })
      case 'share/list': return json({ files: [], next: null, usage: { used: 0, quota: 1000, count: 0 } })
      case 'share/uploads': return json({ uploads: [] })
      case 'reminders': return json({ now: NOW, reminders: [] })
      case 'live': return json({ goal: null, tasks: [] })
      case 'projects/backlog': return json({ text: '', version: '1', limit: 1000 })
      case 'work/board': return json({ revision: 1, projects: [], items: [], stages: [] })
      case 'chat': {
        const { sessions } = sessionsData()
        const chat = sessions.find(item => item.id === url.searchParams.get('session')) ?? sessions[0]
        return json({ session: chat.id, thread: chat.thread, agent: chat.agent, state: chat.state, writable: true, busy: false,
          earlier: 0, messages: [
            ...Array.from({ length: chatLines }, (_, index) => ({ id: `line-${index}`, role: index % 2 ? 'user' : 'assistant', text: `Fixture line ${index + 1}.` })),
            { id: 'hello', role: 'assistant', text: MESSAGE },
          ] })
      }
      case 'split': {
        if (readable !== 'workspace') return json({})
        const data = request.postDataJSON()
        const from = sessionsData().sessions.find(item => item.id === data.session)
        assert.ok(from, 'the split targets an open fixture tab')
        const next = pane(301 + createdTabs.length, 'New fixture tab', { tmux_session: from.tmux_session, group: data.group ?? from.group })
        createdTabs.push(next)
        actions.push({ endpoint, ...data })
        return json({ pane: next.id })
      }
      case 'groups/reorder': {
        const data = request.postDataJSON()
        actions.push({ endpoint, ...data })
        const position = data.groups.indexOf('unstacked')
        if (position >= 0) unstackedAt = position
        groups = [...data.groups.flatMap(id => groups.filter(group => group.id === id)),
          ...groups.filter(group => !data.groups.includes(group.id))]
        return json({ groups, unstacked_at: unstackedAt })
      }
      case 'groups/color': {
        const data = request.postDataJSON()
        actions.push({ endpoint, ...data })
        if (rejectColor) return route.fulfill({ status: 409, json: { error: 'The stack changed.' } })
        groups.find(group => group.id === data.group).color = data.color
        return json({ ok: true })
      }
      case 'groups/move': {
        const data = request.postDataJSON()
        actions.push({ endpoint, ...data })
        session.find(item => item.id === data.pane).group = data.group
        return json({ ok: true })
      }
      case 'groups/ungroup': {
        const data = request.postDataJSON()
        actions.push({ endpoint, ...data })
        groups = groups.filter(group => group.id !== data.group)
        for (const item of session) if (item.group === data.group) item.group = ''
        return json({ ok: true })
      }
      case 'task-tree/close-plan': {
        const pane = url.searchParams.get('pane')
        return json({ plan: 'c'.repeat(64), task: { pane, name: pane, undo: true }, idle: [], working: [] })
      }
      default: return json({})
    }
  })
  return actions
}

const header = page => page.locator('.desktop-top-tabs > .workspace-tabs, .slots > .slot .chat-panel > .chat-header').first()
const pill = (box, id) => box.locator(`.stack-pill[data-group-drop="${id}"]`)
const tab = (box, id) => box.locator(`[role="tab"][data-pane="${id}"]`)
const visible = locator => locator.waitFor({ state: 'visible' })

async function open(browser, { dist = DIST, tablet = false, viewport = WIDE, theme = 'light', reducedMotion = 'reduce', ...options } = {}) {
  const context = await browser.newContext({
    viewport, colorScheme: theme, hasTouch: tablet, isMobile: tablet, reducedMotion, serviceWorkers: 'block',
  })
  const page = await context.newPage()
  page.setDefaultTimeout(7000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.text().startsWith('Tether stopped:')) errors.push(message.text()) })
  try {
    await page.route('**/*', route => {
      const url = new URL(route.request().url())
      if (url.origin !== ORIGIN || !url.pathname.startsWith('/chat/')) return route.abort('blockedbyclient')
      const file = path.resolve(dist, url.pathname.slice('/chat/'.length) || 'index.html')
      if (!file.startsWith(dist + path.sep)) return route.abort('blockedbyclient')
      return route.fulfill({ path: file, contentType: TYPES[path.extname(file)] || 'application/octet-stream' })
    })
    const actions = await mockStacks(page, { ...options, theme })
    await page.goto(`${ORIGIN}/chat/?session=${encodeURIComponent('%1')}`, { waitUntil: 'domcontentloaded' })
    await visible(page.locator('.chat-page .chat-scroll').first().getByText(MESSAGE))
    await page.evaluate(() => document.fonts.ready)
    return { context, page, box: header(page), actions, errors }
  } catch (error) {
    const pageText = await page.locator('body').innerText().catch(() => '')
    await context.close()
    throw new Error(`${error.message}\n${errors.join('\n')}\n${pageText.slice(0, 500)}`, { cause: error })
  }
}

async function fixture(t, options) {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const view = await open(browser, options)
  t.after(() => assert.deepEqual(view.errors, []))
  await visible(pill(view.box, 'primary'))
  return view
}

const pillIds = box => box.locator('.stack-pill').evaluateAll(buttons => buttons.map(button => button.dataset.groupDrop))
const background = button => button.evaluate(node => getComputedStyle(node).backgroundColor)
const stackMenu = (page, name = ATTENTION_STACK) => page.getByRole('dialog', { name, exact: true })

async function checkStackPaint(page, widths) {
  return page.evaluate(async widths => {
    const row = document.querySelector('.workspace-tabs')
    const cells = [...row.querySelectorAll('.workspace-tab-cell')]
    const failures = [], shortNames = []
    const canvas = document.createElement('canvas').getContext('2d')
    const names = cells.filter(cell => cell.hasAttribute('data-current')).map(cell => {
      const name = cell.querySelector('.pane-tab-name'), node = name.firstChild
      const range = document.createRange()
      range.selectNodeContents(node)
      const full = range.getBoundingClientRect().width
      const style = getComputedStyle(name)
      canvas.font = `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`
      range.setEnd(node, Math.min(12, node.length))
      const prefix = range.getBoundingClientRect().width + canvas.measureText('…').width
      return { name, required: Math.min(full, prefix) }
    })
    const crosses = (rect, bounds) => rect.left < bounds.left - .5 || rect.right > bounds.right + .5
      || rect.top < bounds.top - .5 || rect.bottom > bounds.bottom + .5
    const visibleRect = (rect, element, cell) => {
      let { left, right, top, bottom } = rect
      for (let parent = element; parent && parent !== cell; parent = parent.parentElement) {
        const style = getComputedStyle(parent)
        if (style.visibility !== 'visible' || style.opacity === '0') return
        const clip = parent.getBoundingClientRect()
        if (style.overflowX !== 'visible') { left = Math.max(left, clip.left); right = Math.min(right, clip.right) }
        if (style.overflowY !== 'visible') { top = Math.max(top, clip.top); bottom = Math.min(bottom, clip.bottom) }
      }
      if (right > left && bottom > top) return { left, right, top, bottom }
    }
    for (const width of widths) {
      row.style.inlineSize = `${width}px`
      await new Promise(resolve => {
        const observer = new ResizeObserver(() => { observer.disconnect(); resolve() })
        observer.observe(row)
      })
      for (const { name, required } of names) {
        const widthInTab = name.getBoundingClientRect().width
        if (widthInTab + .05 < required) shortNames.push(`${width}px: ${name.textContent} gets ${widthInTab}px of ${required}px`)
      }
      for (const cell of cells) {
        const bounds = cell.getBoundingClientRect()
        const walk = document.createTreeWalker(cell, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT)
        while (walk.nextNode()) {
          const node = walk.currentNode
          const text = node.nodeType === Node.TEXT_NODE
          const element = text ? node.parentElement : node
          if (!text && (getComputedStyle(element).opacity === '0' || getComputedStyle(element).visibility !== 'visible')) continue
          const range = document.createRange()
          if (text) range.selectNodeContents(node)
          for (const rect of (text ? range : element).getClientRects()) {
            const painted = visibleRect(rect, text ? element : element.parentElement, cell)
            if (painted && crosses(painted, bounds)) failures.push(`${width}px: ${node.textContent || element.localName} outside ${cell.querySelector('[role=tab]').dataset.pane}`)
          }
        }
      }
    }
    return { failures: failures.slice(0, 6), shortNames: shortNames.slice(0, 6), checked: widths.length * cells.length }
  }, widths)
}

if (require.main === module) {
  test('laptop pills follow saved order and underline each open stack from pill through last tab', async t => {
    const { box } = await fixture(t)
    const ids = ['primary', 'factory', 'checks', '']
    assert.deepEqual(await pillIds(box), ids)
    assert.deepEqual(await Promise.all(ids.map(id => background(pill(box, id)))),
      ['rgb(219, 27, 42)', 'rgb(161, 66, 244)', 'rgb(200, 11, 168)', 'rgb(95, 99, 105)'])
    assert.equal(await pill(box, 'factory').locator('.stack-badge').innerText(), '1')
    await pill(box, 'factory').click()
    const lines = await box.locator('.tab-stack[data-open]').evaluateAll(stacks => stacks.map(stack => {
      const pill = stack.querySelector('.stack-pill')
      const cells = [...stack.querySelectorAll('.workspace-stack-pill, .workspace-tab-cell:not([data-current])')]
      return {
        color: getComputedStyle(pill).backgroundColor,
        lines: cells.map(cell => getComputedStyle(cell).boxShadow),
      }
    }))
    assert.equal(lines.length, 2)
    for (const { color, lines: shadows } of lines) {
      assert.ok(shadows.length > 1)
      assert.ok(shadows.every(shadow => shadow.includes(color) && shadow.includes('0px -2px') && shadow.includes('inset')))
    }
  })

  test('every nonempty pill toggles without changing the shown chat and keeps its state on reload', async t => {
    const { page, box } = await fixture(t, { readable: true, openStacks: ['factory'] })
    const primary = pill(box, 'primary'), factory = pill(box, 'factory')
    const chat = page.locator('.slots > .slot .chat-panel[data-pane="%1"]')
    const message = chat.locator('.chat-page .chat-scroll').first().getByText(MESSAGE)
    const indicator = box.locator('.workspace-tab-cell[data-current]')
    const checkState = async expanded => {
      assert.equal(await primary.getAttribute('aria-expanded'), String(expanded))
      assert.equal(await primary.getAttribute('title'), expanded ? 'Parent of all' : 'Shows the open chat. Click to show its tabs.')
      assert.equal((await primary.getAttribute('aria-label')).endsWith('shows the open chat'), !expanded)
      assert.equal(await primary.getAttribute('data-shows-chat'), expanded ? null : 'true')
      assert.equal(await box.locator('[role="tab"][aria-selected="true"]').count(), Number(expanded))
      assert.equal(await indicator.isVisible(), expanded)
      assert.equal(await message.isVisible(), true)
      assert.equal(await chat.getByRole('textbox', { name: /Lead integration reviews/ }).isVisible(), true)
      assert.equal(await factory.getAttribute('aria-expanded'), 'true')
      assert.equal(await tab(box, '%8').getAttribute('tabindex'), '0')
    }
    await visible(tab(box, '%1'))
    assert.equal(await primary.getAttribute('aria-expanded'), 'true')
    await primary.click()
    await checkState(false)
    await primary.click()
    await checkState(true)
    await primary.press('Space')
    await checkState(false)
    await primary.press('Enter')
    await checkState(true)
    await primary.press('Enter')
    await checkState(false)
    await page.reload()
    await visible(message)
    await checkState(false)

    const unstacked = pill(box, '')
    await unstacked.press('Space')
    await visible(tab(box, '%7'))
    await unstacked.press('Enter')
    assert.equal(await unstacked.getAttribute('aria-expanded'), 'false')
    await checkState(false)
    await page.locator('.desktop-panel-toggle').click()
    await page.locator('#desktop-sessions .pane-children button[data-select-pane="%7"]').click()
    await visible(tab(box, '%7'))
    assert.equal(await tab(box, '%7').getAttribute('aria-selected'), 'true')
    assert.equal(await unstacked.getAttribute('aria-expanded'), 'true')
    assert.equal(await primary.getAttribute('aria-expanded'), 'false')
  })

  test('the workspace cells contain tab paint as the row shrinks and grows', async t => {
    const { page, box } = await fixture(t, { readable: true })
    await tab(box, '%6').waitFor({ state: 'attached' })
    const widths = [800, 1024, 1200, 1366]
    const { failures, checked } = await checkStackPaint(page, widths)
    assert.deepEqual(failures, [])
    assert.equal(checked, widths.length * 6)
    t.diagnostic(`${checked} cells checked for element and text paint`)
  })

  test('a tab keeps its name ahead of optional chips and exposes the full label', async t => {
    const { box } = await fixture(t, { readable: 'both-chips' })
    const button = tab(box, '%2')
    const label = await button.getAttribute('aria-label')
    assert.ok(label.includes(`Fix redundant status badges, from ${FROM_NAME}`))
    assert.ok(label.includes('1 helper'))
    assert.equal(await button.getAttribute('title'), label)
  })

  test('opening more stacks or adding closed pills keeps the laptop header on one row', async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    await t.test('open Factory and Unstacked', async t => {
      const { context, box, errors } = await open(browser)
      t.after(() => context.close())
      await visible(pill(box, 'primary'))
      assert.equal((await box.boundingBox()).height, 36)
      for (const id of ['factory', '']) {
        await pill(box, id).click()
        assert.equal(await pill(box, id).getAttribute('aria-expanded'), 'true')
      }
      assert.equal(await box.locator('.tab-stack[data-open]').count(), 3)
      assert.equal((await box.boundingBox()).height, 36, 'three open stacks keep one header row')
      assert.deepEqual(errors, [])
    })
    await t.test('12 extra closed stacks', async t => {
      const { context, box, errors } = await open(browser, { extraStacks: 12 })
      t.after(() => context.close())
      await visible(pill(box, 'primary'))
      assert.equal(await box.locator('.stack-pill[aria-expanded="false"]').count(), 15)
      assert.equal((await box.boundingBox()).height, 36, 'many closed pills keep one header row')
      assert.deepEqual(errors, [])
    })
  })

  test('a chat opened from the rail reveals its closed stack and selected tab', async t => {
    const { page, box } = await fixture(t)
    await box.evaluate(row => { row.style.inlineSize = '500px' })
    assert.equal(await pill(box, 'factory').getAttribute('aria-expanded'), 'false')
    await page.locator('.app-rail').getByRole('button', { name: /^Running now:/ }).click()
    await page.getByRole('dialog').getByRole('button', { name: /Factory results/ }).click()
    const selected = tab(box, '%9')
    await visible(selected)
    assert.equal(await selected.getAttribute('aria-selected'), 'true')
    assert.equal(await pill(box, 'factory').getAttribute('aria-expanded'), 'true')
    assert.ok(await selected.evaluate(button => {
      const tab = button.getBoundingClientRect()
      const strip = button.closest('.stack-tabs').getBoundingClientRect()
      return tab.left >= strip.left - 1 && tab.right <= strip.right + 1
    }))
  })

  test('keyboard reaches the pills, opens them, and offers actions on empty and unstacked pills', async t => {
    const { page, box } = await fixture(t)
    const factory = box.getByRole('button', { name: 'Factory and coordinator, 2 tabs, 1 tab needs you, closed', exact: true })
    await pill(box, 'primary').focus()
    await page.keyboard.press('Tab')
    assert.equal(await page.locator(':focus').getAttribute('role'), 'tab')
    await page.keyboard.press('Tab')
    assert.ok(await factory.evaluate(button => button === document.activeElement))
    await page.keyboard.press('Enter')
    await visible(box.getByRole('button', { name: 'Factory and coordinator, 2 tabs, 1 tab needs you, open', exact: true }))
    await page.keyboard.press('Space')
    await visible(factory)
    await page.keyboard.press('Tab')
    assert.equal(await page.locator(':focus').getAttribute('data-group-drop'), 'checks')
    await page.keyboard.press('Enter')
    const emptyMenu = stackMenu(page, EMPTY_STACK)
    await visible(emptyMenu.getByRole('button', { name: 'Start a tab here' }))
    await page.keyboard.press('Escape')
    await pill(box, '').focus()
    await page.keyboard.press('Shift+F10')
    const mainMenu = stackMenu(page, 'Unstacked')
    await visible(mainMenu.getByRole('button', { name: 'New stack…' }))
    await visible(mainMenu.getByRole('button', { name: 'Suggest stacks…' }))
    assert.equal(await mainMenu.getByRole('button', { name: 'Rename stack' }).count(), 0)
    assert.equal(await mainMenu.getByRole('group', { name: 'Stack color' }).count(), 0)
    await visible(mainMenu.getByRole('button', { name: 'Move left' }))
    assert.equal(await pill(box, '').getAttribute('draggable'), 'true')
  })

  test('color choice posts the stack color and the pill updates', async t => {
    const { page, box, actions } = await fixture(t)
    const factory = pill(box, 'factory')
    await factory.click({ button: 'right' })
    const menu = stackMenu(page)
    const swatches = menu.getByRole('group', { name: 'Stack color' }).getByRole('button')
    assert.equal(await swatches.count(), 9)
    const green = menu.getByRole('button', { name: 'Green' })
    await green.click()
    await menu.waitFor({ state: 'hidden' })
    await visible(box.locator('.tab-stack[data-stack-color="green"] .stack-pill'))
    assert.equal(await background(factory), 'rgb(24, 128, 56)')
    assert.deepEqual(actions, [{ endpoint: 'groups/color', session: '$1', group: 'factory', color: 'green' }])
  })

  test('every swatch ring and selected check mark contrasts in light and dark', async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    for (const theme of ['light', 'dark']) {
      await t.test(theme, async t => {
        const { context, page, box, errors } = await open(browser, { theme, viewport: { width: 1280, height: 800 } })
        t.after(() => context.close())
        const factory = pill(box, 'factory')
        await factory.click({ button: 'right' })
        const menu = stackMenu(page)
        const swatches = menu.getByRole('group', { name: 'Stack color' }).getByRole('button')
        await visible(swatches.first())
        await page.mouse.move(0, 799)
        const measure = items => items.evaluateAll(buttons => {
          const luminance = rgb => {
            const [r, g, b] = rgb.match(/\d+/g).map(value => {
              const channel = Number(value) / 255
              return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4
            })
            return 0.2126 * r + 0.7152 * g + 0.0722 * b
          }
          const contrast = (first, second) => {
            const [high, low] = [luminance(first), luminance(second)].sort((a, b) => b - a)
            return (high + 0.05) / (low + 0.05)
          }
          return buttons.map(button => {
            const swatch = button.querySelector('[data-stack-color]')
            const disc = getComputedStyle(swatch)
            const ring = disc.borderTopStyle === 'solid' && parseFloat(disc.borderTopWidth) > 0
            const fill = getComputedStyle(button).backgroundColor
            const adjacent = fill === 'rgba(0, 0, 0, 0)' ? getComputedStyle(button.closest('dialog')).backgroundColor : fill
            const mark = swatch.querySelector('svg')
            return {
              name: button.ariaLabel,
              ring: ring ? contrast(disc.borderTopColor, adjacent) : 0,
              mark: mark ? contrast(getComputedStyle(mark).stroke, disc.backgroundColor) : 0,
            }
          })
        })
        const scores = await measure(swatches)
        assert.equal(scores.length, 9)
        const rings = scores.map(({ name, ring }) => `${name} ${ring.toFixed(2)}:1`)
        t.diagnostic(`Rings: ${rings.join(', ')}`)
        assert.deepEqual(scores.filter(({ ring }) => ring < 3), [], 'every swatch has a 3:1 ring')
        const marks = []
        for (const { name } of scores) {
          const button = menu.getByRole('button', { name, exact: true })
          if (await button.getAttribute('aria-pressed') !== 'true') {
            await button.click()
            await menu.waitFor({ state: 'hidden' })
            await visible(box.locator(`.tab-stack[data-stack-color="${name.toLowerCase()}"] .stack-pill[data-group-drop="factory"]`))
            await factory.click({ button: 'right' })
          }
          assert.equal(await button.getAttribute('aria-pressed'), 'true')
          const [{ mark }] = await measure(button)
          assert.ok(mark >= 3, `${name} selected check mark has ${mark.toFixed(2)}:1 contrast`)
          marks.push(`${name} ${mark.toFixed(2)}:1`)
        }
        t.diagnostic(`Check marks: ${marks.join(', ')}`)
        assert.deepEqual(errors, [])
      })
    }
  })

  test('a rejected color keeps the saved fill and shows the error in the menu', async t => {
    const { page, box } = await fixture(t, { rejectColor: true })
    const factory = pill(box, 'factory')
    const saved = await background(factory)
    await factory.click({ button: 'right' })
    const menu = stackMenu(page)
    await menu.getByRole('button', { name: 'Blue' }).click()
    await visible(menu.getByText('The stack changed.'))
    assert.equal(await background(factory), saved)
    assert.equal(await menu.getByRole('button', { name: 'Purple' }).getAttribute('aria-pressed'), 'true')
  })

  test('pill dragging reorders stacks without changing their colors', async t => {
    const { page, box, actions } = await fixture(t)
    const checks = pill(box, 'checks'), factory = pill(box, 'factory')
    const before = await background(checks)
    const saved = page.waitForResponse('**/mobile/api/groups/reorder')
    await checks.dragTo(factory, { targetPosition: { x: 4, y: 12 } })
    assert.equal((await saved).status(), 200)
    assert.deepEqual(await pillIds(box), ['primary', 'checks', 'factory', ''])
    assert.deepEqual(actions, [{ endpoint: 'groups/reorder', session: '$1', groups: ['primary', 'checks', 'factory', 'unstacked'] }])
    assert.equal(await background(checks), before)
  })

  test('stack tabs, pills and the row use an arrow except during a tab drag', async t => {
    const { page, box } = await fixture(t, { twoLoose: true, openStacks: ['primary', ''],
      viewport: { width: 2200, height: 768 }, reducedMotion: 'no-preference' })
    const cursor = locator => locator.evaluate(node => getComputedStyle(node).cursor)
    const dragged = tab(box, '%8')
    const controls = [pill(box, 'factory'), dragged, box.locator('.stack-tabs'), box.locator('.tab-add')]
    for (const item of controls) assert.equal(await cursor(item), 'default')
    const { x, y, width, height } = await tab(box, '%11').boundingBox()
    await dragged.hover()
    await page.mouse.down()
    try {
      await page.mouse.move(x + width * .3, y + height / 2, { steps: 6 })
      await box.locator('[role="tab"].dragging').waitFor()
      for (const item of controls) assert.equal(await cursor(item), 'grabbing')
      await box.locator('.stack-tabs').evaluate(strip => {
        window.addEventListener('mouseup', () => {
          strip.dataset.cursorAtRelease = getComputedStyle(strip).cursor
        }, { once: true })
      })
    } finally {
      await page.mouse.up()
    }
    assert.equal(await box.locator('.stack-tabs').getAttribute('data-cursor-at-release'), 'default')
    await box.locator('[role="tab"].dragging').waitFor({ state: 'detached' })
    for (const item of controls) assert.equal(await cursor(item), 'default')
  })

  test('Unstacked reorders across reload by dragging and from its menu', async t => {
    const { page, box, actions } = await fixture(t)
    const loose = pill(box, ''), factory = pill(box, 'factory')
    assert.equal(await loose.getAttribute('draggable'), 'true')
    const saved = page.waitForResponse('**/mobile/api/groups/reorder')
    await loose.dragTo(factory, { targetPosition: { x: 4, y: 12 } })
    assert.equal((await saved).status(), 200)
    assert.deepEqual(actions, [{ endpoint: 'groups/reorder', session: '$1', groups: ['primary', 'unstacked', 'factory', 'checks'] }])
    await page.reload()
    await loose.waitFor()
    assert.deepEqual(await pillIds(box), ['primary', '', 'factory', 'checks'])
    await loose.press('Shift+F10')
    const moved = page.waitForResponse('**/mobile/api/groups/reorder')
    await stackMenu(page, 'Unstacked').getByRole('button', { name: 'Move left' }).click()
    assert.equal((await moved).status(), 200)
    await page.waitForFunction(() => document.querySelector('.stack-pill')?.dataset.groupDrop === '')
  })

  test('slot headers use an arrow except during a slot swap', async t => {
    const { page, box } = await fixture(t, { count: 2 })
    const slots = page.locator('.slots > .slot')
    const headers = slots.locator('.chat-header')
    const cursors = () => headers.evaluateAll(items => items.map(item => getComputedStyle(item).cursor))
    const panes = () => slots.locator('.chat-panel').evaluateAll(items => items.map(item => item.dataset.pane))
    const before = await panes()
    assert.deepEqual(await cursors(), ['default', 'default'])
    const start = await headers.first().locator('.slot-badge').boundingBox()
    const target = await slots.nth(1).boundingBox()
    await page.mouse.move(start.x + start.width / 2, start.y + start.height / 2)
    await page.mouse.down()
    try {
      await page.mouse.move(start.x + 30, start.y + 30, { steps: 4 })
      await headers.first().and(page.locator('[data-slot-dragging]')).waitFor()
      assert.deepEqual(await cursors(), ['grabbing', 'default'])
      await page.mouse.move(target.x + target.width / 2, target.y + target.height / 2, { steps: 8 })
    } finally {
      await page.mouse.up()
    }
    await page.waitForFunction(pane => document.querySelector('.slots > .slot:first-child .chat-panel')?.dataset.pane === pane, before[1])
    assert.deepEqual(await panes(), [...before].reverse())
    assert.equal(await headers.and(page.locator('[data-slot-dragging]')).count(), 0)
    assert.deepEqual(await cursors(), ['default', 'default'])
  })

  test('tabs drag within Unstacked and into and out of a named stack', async t => {
    const { page, box, actions } = await fixture(t, { twoLoose: true, openStacks: ['primary', ''],
      viewport: { width: 2200, height: 768 } })
    const loose = box.getByRole('tablist', { name: 'Unstacked' })
    const dragTab = async (id, target, ratio = .5) => {
      const { x, y, width, height } = await target.boundingBox()
      await tab(box, id).hover()
      await page.mouse.down()
      await page.mouse.move(x + width * ratio, y + height / 2, { steps: 6 })
      await page.mouse.up()
    }
    await dragTab('%8', tab(loose, '%11'), .8)
    assert.deepEqual(await loose.getByRole('tab').evaluateAll(items => items.map(item => item.dataset.pane)), ['%11', '%8'])
    const intoStack = page.waitForResponse('**/mobile/api/groups/move')
    await dragTab('%8', pill(box, 'factory'))
    assert.equal((await intoStack).status(), 200)
    await pill(box, 'factory').click()
    await visible(tab(box.getByRole('tablist', { name: ATTENTION_STACK }), '%8'))
    const intoLoose = page.waitForResponse('**/mobile/api/groups/move')
    await dragTab('%8', pill(box, ''))
    assert.equal((await intoLoose).status(), 200)
    await visible(tab(loose, '%8'))
    assert.deepEqual(actions, [
      { endpoint: 'groups/move', session: '$1', pane: '%8', group: 'factory' },
      { endpoint: 'groups/move', session: '$1', pane: '%8', group: null },
    ])
  })

  test('tab drops on a pill and between tabs move the tab into the target stack', async t => {
    const { page, box, actions } = await fixture(t, { viewport: { width: 1740, height: 768 } })
    const move = async (id, x, y) => {
      const button = tab(box, id)
      await button.hover()
      await page.mouse.down()
      await page.mouse.move(x, y, { steps: 5 })
      const saved = page.waitForResponse('**/mobile/api/groups/move')
      await page.mouse.up()
      assert.equal((await saved).status(), 200)
    }
    const factory = pill(box, 'factory')
    const target = await factory.boundingBox()
    await move('%2', target.x + target.width / 2, target.y + target.height / 2)
    await factory.click()
    const destination = box.getByRole('tablist', { name: ATTENTION_STACK })
    await visible(tab(destination, '%2'))
    const [left, right] = await Promise.all(['%9', '%10'].map(id => tab(destination, id).boundingBox()))
    await move('%3', (left.x + left.width + right.x) / 2, left.y + left.height / 2)
    await visible(tab(destination, '%3'))
    assert.deepEqual(actions, [
      { endpoint: 'groups/move', session: '$1', pane: '%2', group: 'factory' },
      { endpoint: 'groups/move', session: '$1', pane: '%3', group: 'factory' },
    ])
  })

  test('the shown tab opens its destination when it changes stacks', async t => {
    await t.test('drop the shown tab onto a closed pill', async t => {
      const { page, box, actions } = await fixture(t, { viewport: { width: 1740, height: 768 } })
      const primary = pill(box, 'primary'), factory = pill(box, 'factory')
      const active = tab(box, '%1')
      assert.equal(await active.getAttribute('aria-selected'), 'true')
      assert.equal(await factory.getAttribute('aria-expanded'), 'false')
      const target = await factory.boundingBox()
      await active.hover()
      await page.mouse.down()
      await page.mouse.move(target.x + target.width / 2, target.y + target.height / 2, { steps: 5 })
      const moved = page.waitForResponse('**/mobile/api/groups/move')
      await page.mouse.up()
      assert.equal((await moved).status(), 200)
      await tab(box.locator('.stack-tablist[data-group-drop="primary"]'), '%1').waitFor({ state: 'detached' })
      assert.equal(await factory.getAttribute('aria-expanded'), 'true')
      assert.equal(await primary.getAttribute('aria-expanded'), 'true')
      const destination = box.locator('.stack-tablist[data-group-drop="factory"]')
      assert.equal(await tab(destination, '%1').getAttribute('aria-selected'), 'true')
      assert.deepEqual(actions, [{ endpoint: 'groups/move', session: '$1', pane: '%1', group: 'factory' }])

      await factory.click()
      assert.equal(await factory.getAttribute('aria-expanded'), 'false')
      await page.reload()
      await visible(page.locator('.chat-panel[data-pane="%1"] .chat-scroll').first().getByText(MESSAGE))
      assert.equal(await factory.getAttribute('aria-expanded'), 'false')
      assert.equal(await active.count(), 0)
    })

    await t.test('unstack the shown tab', async t => {
      const { page, box, actions } = await fixture(t)
      const primary = pill(box, 'primary'), unstacked = pill(box, '')
      assert.equal(await unstacked.getAttribute('aria-expanded'), 'false')
      await primary.click({ button: 'right' })
      await stackMenu(page, 'Parent of all').getByRole('button', { name: /^Unstack/ }).click()
      await primary.waitFor({ state: 'detached' })
      assert.equal(await unstacked.getAttribute('aria-expanded'), 'true')
      assert.equal(await tab(box.locator('.stack-tablist[data-group-drop=""]'), '%1').getAttribute('aria-selected'), 'true')
      assert.deepEqual(actions, [{ endpoint: 'groups/ungroup', session: '$1', group: 'primary' }])
    })
  })

  test('the pills stay out of the noncompact stack row', async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    const { page, context, errors } = await open(browser, { viewport: { width: 800, height: 768 } })
    t.after(() => context.close())
    await visible(page.locator('.group-row .group-tab').first())
    assert.equal(await page.locator('.stack-pill').count(), 0)
    assert.deepEqual(errors, [])
  })

}

module.exports = { mockStacks, open, checkStackPaint, pill, tab, WIDE }
