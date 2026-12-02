// Exercise stacks in the real app. All sessions and writes belong to the fixture.
const assert = require('node:assert/strict')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const BASELINE = process.env.STACK_GROUPS_BASELINE_DIST
const ORIGIN = 'http://stack-groups.test'
const WIDE = { width: 1366, height: 768 }
const READABLE_TAB = 150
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
const MIXED_TITLES = ['Outbox', 'Release readiness check', 'Rail fixes', 'Deployment checklist', 'API', 'Session handoff', 'Export audit']
const FROM_NAME = 'Plan the compact desktop layout and compare it with the tablet'
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.woff2': 'font/woff2', '.svg': 'image/svg+xml' }
const pane = (id, name, fields = {}) => ({
  id: `%${id}`, tmux_session: '$1', label: `Project:0.${id}`, pane_name: name,
  thread: `fixture-${id}`, state: 'Idle', agent: 'claude', dir: '/work', writable: true, ...fields,
})

function readableSessions(count, bothChips) {
  const sessions = [], groups = {}
  for (let slot = 0; slot < count; slot++) {
    const session = `$${slot + 1}`, base = slot * 100
    groups[session] = [{ ...GROUPS[0], color: 'green' }, ...GROUPS.slice(1)]
    const task = (id, name, fields = {}) => pane(base + id, name, {
      tmux_session: session, label: `Readable stacks ${slot + 1}:0.${id}`, group: 'primary', ...fields,
    })
    const from = { pane: '%999', name: FROM_NAME, live: false }
    sessions.push(
      task(2, 'Fix redundant status badges', bothChips ? { from } : {}),
      task(3, 'Fix chat history paging', { state: 'Working' }),
      task(1, 'Lead integration reviews', { coordinator: 'all' }),
      task(4, 'Review decision record', { role: 'advisor', state: 'Working' }),
      task(5, 'Confirm viewport widths', { from }),
      task(6, '', { agent: 'codex' }),
      task(7, 'Loose notes', { group: '' }),
      task(8, 'Factory results', { group: 'factory' }),
      task(9, 'Run layout checks', { group: 'checks' }),
      task(10, 'Verify badge contrast', { task: `%${base + 2}` }),
    )
  }
  return { sessions, groups }
}

const matrixKey = ({ shown, opened, closed, titleLength }) => `Matrix ${shown}-${opened}-${closed}${titleLength ? `-${titleLength}` : ''}`
const matrixName = (matrix, slot) => `${matrixKey(matrix)} slot ${slot + 1}`
const matrixPane = slot => `%${slot * 100 + 10}`
const matrixOther = index => `matrix-open-${index + 1}`
const matrixOpen = matrix => ['primary', ...Array.from({ length: 3 }, (_, index) => matrixOther(index)), ...(matrix.closed === 0 ? [''] : [])]

function matrixSessions(matrix, count) {
  const sessions = [], groups = {}
  const onlyNamed = !!matrix.titleLength
  const onlyUnstacked = !onlyNamed && matrix.opened === 1 && matrix.closed === 0
  const namedOpen = matrix.opened - (matrix.closed === 0 && !onlyUnstacked ? 2 : 1)
  for (let slot = 0; slot < count; slot++) {
    const session = `$${slot + 1}`, first = slot * 100 + 1
    const named = (id, name) => ({ id, name, project: '' })
    const other = Array.from({ length: onlyNamed ? 0 : namedOpen }, (_, index) => named(matrixOther(index), `Open work ${index + 1}`))
    const closed = Array.from({ length: Math.max(matrix.closed - 1, 0) }, (_, index) => named(`matrix-closed-${index}`,
      matrix.pillSizing && !index ? 'International deployment coordination' : `Closed queue ${index + 1}`))
    groups[session] = onlyUnstacked ? [] : [...other, ...closed, named('primary', GROUPS[0].name)]
    const task = (id, title, group, fields) => pane(id, title, { tmux_session: session, label: `${matrixName(matrix, slot)}:0.${id}`, group, ...fields })
    const target = onlyUnstacked ? '' : 'primary'
    const title = (index, fallback) => onlyNamed ? (index ? `Q${index}` : 'QA').padEnd(matrix.titleLength, 'W') : fallback
    for (let index = 1; index < matrix.shown; index++) {
      sessions.push(task(first + index, title(index, matrix.pillSizing ? MIXED_TITLES[index - 1] : `Check ${index}`), target))
    }
    // Select the last tab in the shown stack so resizing must reveal it in an overflowing row.
    sessions.push(task(first + 9, title(0, 'Compact layout'), target))
    const extra = onlyUnstacked || onlyNamed ? [] : [...other.map(group => group.id), '']
    extra.forEach((id, index) => {
      sessions.push(task(first + 20 + index * 2, 'Review the integration handoff', id))
      if (!matrix.pillSizing) sessions.push(task(first + 21 + index * 2, 'Prepare the deployment checklist', id))
    })
    if (matrix.pillSizing && closed.length) sessions.push(task(first + 40, 'Needs a decision', closed[0].id, { state: 'Approval' }))
  }
  return { sessions, groups }
}

async function mockStacks(page, { count = 1, theme, titles = TITLES, rejectColor = false, openStacks = [], extraStacks = 0, onlyPrimary = false, matrix, readable, twoLoose = false, sidebar = false } = {}) {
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
  if (matrix) {
    desktop.panes = Array.from({ length: count }, (_, slot) => matrixPane(slot))
  } else if (readable) {
    desktop.panes = Array.from({ length: count }, (_, slot) => `%${slot * 100 + 1}`)
  }
  if (matrix || readable) desktop.guests = desktop.panes.slice(1)
  const preferences = {
    selected: matrix ? matrixPane(0) : '%1', theme, voiceOff: false, voiceSound: false, sideMode: 'sessions', recentStrip: false,
    layout: { desktop },
  }
  const prefs = prefsStore({ prefs: preferences })
  const actions = []
  const opened = matrix ? Array(count).fill(matrixOpen(matrix)) : [openStacks]
  const sessionsData = () => {
    if (matrix) return matrixSessions(matrix, count)
    if (readable) return readableSessions(count, readable === 'both-chips')
    return { sessions: session, groups: { $1: groups }, unstacked_at: { $1: unstackedAt } }
  }
  await page.addInitScript(({ preferences, now, opened }) => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(preferences))
    localStorage.setItem('tether.backlog.seen', '1')
    localStorage.setItem('tether.tablet.sessions-panel', 'closed')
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
      case 'reminders': return json({ now: NOW, reminders: [] })
      case 'live': return json({ goal: null, tasks: [] })
      case 'projects/backlog': return json({ text: '', version: '1', limit: 1000 })
      case 'work/board': return json({ revision: 1, projects: [], items: [], stages: [] })
      case 'chat': {
        const { sessions } = sessionsData()
        const chat = sessions.find(item => item.id === url.searchParams.get('session')) ?? sessions[0]
        return json({ session: chat.id, thread: chat.thread, agent: chat.agent, state: chat.state, writable: true, busy: false,
          earlier: 0, messages: [{ id: 'hello', role: 'assistant', text: MESSAGE }] })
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
      default: return json({})
    }
  })
  return actions
}

const header = page => page.locator('.slots > .slot .chat-panel > .chat-header').first()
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
    await page.goto(`${ORIGIN}/chat/?session=${encodeURIComponent(options.matrix ? matrixPane(0) : '%1')}`, { waitUntil: 'domcontentloaded' })
    await visible(page.locator('.chat-page .chat-scroll').first().getByText(MESSAGE))
    await page.evaluate(() => document.fonts.ready)
    return { context, page, box: header(page), actions, errors }
  } catch (error) {
    const pageText = await page.locator('body').innerText().catch(() => '')
    await context.close()
    throw new Error(`${error.message}\n${errors.join('\n')}\n${pageText.slice(0, 500)}`, { cause: error })
  }
}

const descendingWidths = [1366, ...Array.from({ length: 68 }, (_, index) => 280 + index * 16).reverse()]
const sweepWidths = [...descendingWidths, ...descendingWidths.slice(0, -1).reverse()]

async function sweep(page, mode = 'measure', widths = sweepWidths) {
  if (mode === 'active') await page.bringToFront()
  if (mode === 'controls') await page.keyboard.press('Shift')
  if (mode === 'hover') await page.exposeFunction('moveSweepPointer', (x, y) => page.mouse.move(x, y))
  return page.evaluate(async ({ widths, mode, readable }) => {
    const slots = [...document.querySelectorAll('.slots > .slot')]
    const grid = slots[0].parentElement
    const columns = getComputedStyle(grid).gridTemplateColumns.split(' ').length
    const headers = slots.map(slot => slot.querySelector('.chat-panel > .chat-header'))
    const columnDividers = [...grid.querySelectorAll(':scope > .slot-divider.vertical')]
    const result = []
    const points = { rest: 0, focus: 0, hover: 0 }
    const settle = () => new Promise(resolve => {
      // Observe after the app has mounted its own observer, which reveals the active tab on resize.
      const observer = new ResizeObserver(() => { observer.disconnect(); resolve() })
      observer.observe(slots[0])
    })
    const show = (control, strip) => {
      if (!strip.contains(control)) return
      const view = strip.getBoundingClientRect()
      const box = control.getBoundingClientRect()
      if (box.left < view.left) strip.scrollLeft += Math.floor(box.left - view.left)
      if (box.right > view.right) strip.scrollLeft += Math.ceil(box.right - view.right)
    }
    const closeVisible = control => {
      const style = getComputedStyle(control)
      return style.visibility === 'visible' && style.display !== 'none' && style.pointerEvents !== 'none'
    }
    const check = (control, width, index, strip, state) => {
      show(control, strip)
      const { left, right, top, bottom } = control.getBoundingClientRect()
      const x = (left + right) / 2, y = (top + bottom) / 2
      const view = strip.contains(control) ? strip.getBoundingClientRect() : null
      const scroll = strip.scrollLeft
      for (const [pointX, atY] of [[x, y], [left + 4, y], [right - 4, y], [x, top + 4], [x, bottom - 4]]) {
        let atX = pointX
        // An open pill can be wider than the strip. Scroll each sample into view in that case.
        if (view && right - left > view.width) {
          atX -= strip.scrollLeft - scroll
          if (atX < view.left + 1) strip.scrollLeft += Math.floor(atX - view.left - 1)
          if (atX > view.right - 1) strip.scrollLeft += Math.ceil(atX - view.right + 1)
          atX = pointX - (strip.scrollLeft - scroll)
        }
        const hit = document.elementFromPoint(atX, atY)?.closest('button')
        if (hit !== control) {
          const name = control.getAttribute('aria-label')
          throw new Error(`${width}px, slot ${index + 1}, ${state}: ${name} at ${atX},${atY} hit ${hit?.getAttribute('aria-label') || hit?.className || 'no button'}`)
        }
        points[state]++
      }
    }
    const resize = width => {
      if (slots.length > 1) grid.style.gridTemplateColumns = `repeat(${columns}, ${width}px)`
      for (const slot of slots) { slot.style.inlineSize = `${width}px`; slot.style.flex = 'none' }
      // The app sizes these from the real column widths. Follow the synthetic widths here too.
      const gridLeft = grid.getBoundingClientRect().left
      const gap = parseFloat(getComputedStyle(grid).columnGap)
      columnDividers.forEach((divider, index) => {
        divider.style.left = `${slots[index].getBoundingClientRect().right - gridLeft + (gap - divider.offsetWidth) / 2}px`
      })
    }
    const validStackSize = (header, strip, active, label) => {
      const tabs = header.querySelector('.chat-header-tabs')
      const tools = header.querySelector('.chat-header-tools')
      const close = active.parentElement.querySelector('.tab-close')
      const bounds = strip.getBoundingClientRect()
      if (close) {
        const control = close.getBoundingClientRect()
        assert(control.left >= bounds.left - 1 && control.right <= bounds.right + 1, label + ': clipped close control')
      }
      const size = parseFloat(getComputedStyle(strip).containIntrinsicInlineSize)
      assert(size === readable, label + ': header reserve ' + size)
      const wrapped = tabs.offsetTop !== tools.offsetTop
      assert(header.offsetHeight === (wrapped ? 80 : 40), label + ': expected one or two rows')
      const padding = element => {
        const style = getComputedStyle(element)
        return ['paddingInlineStart', 'paddingInlineEnd', 'borderInlineStartWidth', 'borderInlineEndWidth']
          .reduce((sum, key) => sum + parseFloat(style[key]), 0)
      }
      const fixed = [...tools.children].filter(node => node.offsetWidth && getComputedStyle(node).position !== 'absolute')
      const toolMinimum = fixed.reduce((size, tool) => {
        const style = getComputedStyle(tool)
        const width = tool.matches('.chat-title') ? parseFloat(style.minWidth) : tool.getBoundingClientRect().width
        return size + width + parseFloat(style.marginInlineStart) + parseFloat(style.marginInlineEnd)
      }, padding(tools) + (fixed.length - 1) * (parseFloat(getComputedStyle(tools).columnGap) || 0))
      const tabsOverhead = tabs.getBoundingClientRect().width - bounds.width
      const capacity = header.getBoundingClientRect().width - padding(header) - tabsOverhead - toolMinimum
      // Browser layout aligns to 1/64 CSS px. Keep the tolerance below one pixel at the wrap boundary.
      assert(wrapped ? capacity < readable + .05 : capacity >= readable - .05,
        label + ': wraps ' + wrapped + ' with ' + capacity + 'px available')
      const floor = wrapped ? Math.min(readable, bounds.width) : readable
      assert(active.getBoundingClientRect().width >= floor - .05, label + ': tab below the ' + floor + 'px floor')
    }
    const assert = (condition, error) => { if (!condition) throw new Error(error) }
    const alwaysVisible = tab => tab.ariaSelected === 'true' || tab.getBoundingClientRect().width >= 160
    if (mode === 'hover') {
      for (const width of widths) {
        resize(width)
        await settle()
        for (const [index, header] of headers.entries()) {
          const strip = header.querySelector('.stack-tabs')
          const scroll = strip.scrollLeft
          for (const close of strip.querySelectorAll('.tab-close:not(.current)')) {
            const tab = close.previousElementSibling
            if (alwaysVisible(tab)) continue
            show(tab, strip)
            const box = tab.getBoundingClientRect()
            const atX = box.left + box.width / 2, atY = box.top + box.height / 2
            // Move the real pointer after the resize and scroll establish the tab position.
            await window.moveSweepPointer(atX, atY)
            if (document.elementFromPoint(atX, atY)?.closest('[role="tab"]') !== tab
                || !tab.matches(':hover') || !closeVisible(close)) {
              throw new Error(`${width}px, slot ${index + 1}: ${close.ariaLabel} is hidden on mouse hover`)
            }
            check(close, width, index, strip, 'hover')
          }
          strip.scrollLeft = scroll
        }
      }
      return { rows: result, points }
    }
    for (const width of widths) {
      resize(width)
      // A height-only read flushes CSS layout. The active and hit checks also need the app's resize observer.
      if (mode !== 'measure') await settle()
      result.push(headers.map((header, index) => [slots[index].getBoundingClientRect().width, header.getBoundingClientRect().height,
        mode === 'active' ? parseFloat(getComputedStyle(header.querySelector('.pane-tabs')).containIntrinsicInlineSize) : null]))
      if (mode === 'active') {
        headers.forEach((header, index) => {
          const strip = header.querySelector('.pane-tabs')
          const active = header.querySelector('[role="tab"][aria-selected="true"]')
          const view = strip.getBoundingClientRect(), tab = active.getBoundingClientRect()
          const label = `${width}px, slot ${index + 1}`
          if (tab.left < view.left - 1 || tab.right > view.right + 1) {
            throw new Error(`${label}: shown tab ${tab.left}–${tab.right} is clipped by ${view.left}–${view.right}`)
          }
          if (strip.classList.contains('stack-tabs')) validStackSize(header, strip, active, label)
        })
        continue
      }
      if (mode === 'measure') continue
      for (const [index, header] of headers.entries()) {
        const strip = header.querySelector('.stack-tabs')
        const scroll = strip.scrollLeft
        for (const control of header.querySelectorAll('.stack-pill, [role="tab"], .tab-add, .tab-close')) {
          if (!control.classList.contains('tab-close')) {
            check(control, width, index, strip, 'rest')
            continue
          }
          const tab = control.previousElementSibling
          const visibleAtRest = alwaysVisible(tab)
          if (closeVisible(control) !== visibleAtRest) {
            throw new Error(`${width}px, slot ${index + 1}: ${control.ariaLabel} has the wrong visibility at rest`)
          }
          if (visibleAtRest) {
            check(control, width, index, strip, 'rest')
          } else {
            show(tab, strip)
            tab.focus({ preventScroll: true })
            if (!tab.matches(':focus-visible') || !closeVisible(control)) {
              throw new Error(`${width}px, slot ${index + 1}: ${control.ariaLabel} is hidden on keyboard focus`)
            }
            check(control, width, index, strip, 'focus')
            tab.blur()
          }
        }
        strip.scrollLeft = scroll
      }
    }
    return { rows: result, points }
  }, { widths, mode, readable: READABLE_TAB })
}

async function wrapWidths(browser, compareWith, options = {}) {
  const { widths = sweepWidths, ...fixture } = options
  const results = []
  const openIds = ['primary', ...(options.openStacks ?? [])]
  for (const count of [1, 2, 3, 4]) {
    const after = await open(browser, { ...fixture, count })
    const before = await open(browser, { ...fixture, count, dist: compareWith })
    try {
      await visible(pill(after.box, 'primary'))
      for (const view of [before, after]) await visible(view.page.locator('.slots > .slot').nth(count - 1).locator('.chat-header-tabs'))
      assert.deepEqual(await after.page.locator('.tab-stack[data-open] > .stack-pill').evaluateAll(items => items.map(item => item.dataset.groupDrop)), Array(count).fill(openIds).flat())
      const [{ rows: baseline }, { rows: actual }] = await Promise.all([sweep(before.page, 'measure', widths), sweep(after.page, 'active', widths)])
      const max = Math.max(...baseline.flat().map(([, height]) => height))
      assert.equal(max, 80, `main has a two-row header in the ${count}-slot layout`)
      const early = { shrinking: new Set(), growing: new Set() }
      for (let step = 0; step < widths.length; step++) {
        for (let i = 0; i < count; i++) {
          const [width, height] = actual[step][i]
          const [baseWidth, baseHeight] = baseline[step][i]
          assert.equal(width, widths[step], 'measured slot width')
          assert.equal(width, baseWidth, 'same width on main')
          assert.ok(height <= max, `${count} slots, slot ${i + 1} at ${width}px has ${height}px (maximum ${max}px)`)
          if (height > baseHeight) early[step === 0 || width < widths[step - 1] ? 'shrinking' : 'growing'].add(width)
        }
      }
      assert.deepEqual(before.errors, [])
      assert.deepEqual(after.errors, [])
      const shrinking = [...early.shrinking].sort((a, b) => a - b)
      const growing = [...early.growing].sort((a, b) => a - b)
      const wraps = [...new Set([...shrinking, ...growing])].sort((a, b) => a - b)
      const firstRow = rows => Math.min(...rows.filter(row => row.every(([, height]) => height === 40)).map(row => row[0][0]))
      results.push({ count, max: Math.max(...actual.flat().map(([, height]) => height)), wraps, shrinking, growing,
        mainFirstRow: firstRow(baseline), candidateFirstRow: firstRow(actual) })
    } finally {
      await Promise.all([before.context.close(), after.context.close()])
    }
  }
  return results
}

async function refreshMatrix(view, matrix, count, grouped) {
  await view.page.evaluate(({ count, opened }) => {
    for (let slot = 0; slot < count; slot++) {
      const key = `tether.openStacks.$${slot + 1}`, newValue = JSON.stringify(opened)
      localStorage.setItem(key, newValue)
      window.dispatchEvent(new StorageEvent('storage', { key, newValue }))
    }
    document.dispatchEvent(new Event('visibilitychange'))
  }, { count, opened: matrixOpen(matrix) })
  await view.page.waitForFunction(({ panes, grouped, shown, opened, closed, titleLength, label }) => {
    const headers = [...document.querySelectorAll('.slots > .slot .chat-panel > .chat-header')]
    return headers.length === panes.length && headers.every((header, slot) => {
      const strip = header.querySelector('.pane-tabs')
      if (!strip?.ariaLabel.includes(label)) return false
      const active = strip.querySelector('[role="tab"][aria-selected="true"]')
      if (active?.dataset.pane !== panes[slot]) return false
      // Before stack pills, the baseline renders only the shown stack's tabs.
      if (!grouped && !strip.classList.contains('stack-tabs')) return strip.querySelectorAll('[role="tab"]').length === shown
      if (!closed && opened === 1 && !titleLength) {
        return !strip.querySelector('.stack-pill') && strip.querySelectorAll('[role="tab"]').length === shown
      }
      return active.closest('.tab-stack')?.querySelectorAll('[role="tab"]').length === shown
        && strip.querySelectorAll('.stack-pill[aria-expanded="true"]').length === opened
        && strip.querySelectorAll('.stack-pill[aria-expanded="false"]').length === closed + (titleLength ? 1 : 0)
    })
  }, {
    ...matrix, grouped,
    panes: Array.from({ length: count }, (_, slot) => matrixPane(slot)),
    label: `${matrixKey(matrix)} `,
  })
}

function compareWraps(baseline, candidate, widths, early) {
  for (const [index, row] of candidate.entries()) {
    for (const [slot, [width, height]] of row.entries()) {
      const [baseWidth, baseHeight] = baseline[index][slot]
      assert.equal(width, widths[index])
      assert.equal(baseWidth, width)
      assert.ok(height === 40 || height === 80, `${width}px, slot ${slot + 1}: ${height}px header`)
      if (height > baseHeight) early.add(width)
    }
  }
}

const reportWraps = early => `Earlier wraps vs. 3491d2d0 (slot widths): ${[...early].sort((a, b) => a - b).join(', ') || 'none'}`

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

async function sizeSlot(page, width) {
  await page.locator('.slots > .slot').first().evaluate(async (slot, size) => {
    slot.style.inlineSize = `${size}px`
    slot.style.flex = 'none'
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
  }, width)
}

async function checkStackPaint(page) {
  return page.evaluate(async widths => {
    const slot = document.querySelector('.slots > .slot')
    const cells = [...slot.querySelectorAll('.stack-tab')]
    const failures = [], shortNames = []
    const canvas = document.createElement('canvas').getContext('2d')
    const names = cells.map(cell => {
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
      slot.style.inlineSize = `${width}px`
      slot.style.flex = 'none'
      await new Promise(resolve => {
        const observer = new ResizeObserver(() => { observer.disconnect(); resolve() })
        observer.observe(slot)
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
  }, sweepWidths)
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
      const tabs = [...stack.querySelectorAll('[role="tab"]')].map(tab => tab.getBoundingClientRect())
      const box = stack.getBoundingClientRect()
      const css = getComputedStyle(stack), line = parseFloat(css.borderBottomWidth)
      return {
        color: css.borderBottomColor, fill: getComputedStyle(pill).backgroundColor, line,
        from: box.left - pill.getBoundingClientRect().left, to: box.right - tabs.at(-1).right,
        clearance: Math.min(...tabs.map(tab => box.bottom - line - tab.bottom)),
      }
    }))
    assert.equal(lines.length, 2)
    for (const { color, fill, line, from, to, clearance } of lines) {
      assert.equal(color, fill)
      assert.equal(line, 2)
      assert.ok(Math.abs(from) < 0.5 && Math.abs(to) < 0.5 && clearance >= -0.5)
    }
  })

  test('every nonempty pill toggles without changing the shown chat and keeps its state on reload', async t => {
    const { page, box } = await fixture(t, { readable: true, openStacks: ['factory'] })
    const primary = pill(box, 'primary'), factory = pill(box, 'factory')
    const chat = page.locator('.slots > .slot .chat-panel[data-pane="%1"]')
    const message = chat.locator('.chat-page .chat-scroll').first().getByText(MESSAGE)
    const indicator = box.locator('.pane-tab-pill')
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
    await page.locator('.app-rail').getByRole('button', { name: /^Sessions panel/ }).click()
    await page.locator('#desktop-sessions .pane-children button[data-select-pane="%7"]').click()
    await visible(tab(box, '%7'))
    assert.equal(await tab(box, '%7').getAttribute('aria-selected'), 'true')
    assert.equal(await unstacked.getAttribute('aria-expanded'), 'true')
    assert.equal(await primary.getAttribute('aria-expanded'), 'false')
  })

  test('stack tabs contain the paint and show twelve characters as the row shrinks and grows', async t => {
    const { page, box } = await fixture(t, { readable: true })
    await tab(box, '%6').waitFor({ state: 'attached' })
    const { failures, shortNames, checked } = await checkStackPaint(page)
    assert.deepEqual(failures, [])
    assert.deepEqual(shortNames, [])
    assert.equal(checked, sweepWidths.length * 6)
    t.diagnostic(`${checked} cells checked for element and text paint and the first twelve characters`)
  })

  test('a tab keeps its name ahead of optional chips and exposes the full label', async t => {
    const { box } = await fixture(t, { readable: 'both-chips' })
    const button = tab(box, '%2')
    const label = await button.getAttribute('aria-label')
    assert.ok(label.includes(`Fix redundant status badges, from ${FROM_NAME}`))
    assert.ok(label.includes('1 helper'))
    const observations = await button.evaluate(async button => {
      const cell = button.closest('.stack-tab'), row = cell.closest('.stack-tabs-row')
      const column = [...cell.parentElement.children].indexOf(cell) + 1
      const tracks = getComputedStyle(row).gridTemplateColumns.split(' ')
      const name = button.querySelector('.pane-tab-name'), from = button.querySelector('.task-from'), count = button.querySelector('.task-count')
      const range = document.createRange()
      range.setStart(name.firstChild, 0)
      range.setEnd(name.firstChild, 12)
      const text = getComputedStyle(name)
      const canvas = document.createElement('canvas').getContext('2d')
      canvas.font = `${text.fontWeight} ${text.fontSize} ${text.fontFamily}`
      const required = range.getBoundingClientRect().width + canvas.measureText('…').width
      const results = []
      for (const width of [360, 250, 120]) {
        tracks[column] = `${width}px`
        row.style.gridTemplateColumns = tracks.join(' ')
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
        results.push({
          width,
          readable: name.getBoundingClientRect().width >= required,
          countShown: count.getClientRects().length > 0,
          fromShown: from.getClientRects().length > 0,
          fromClipped: from.scrollWidth > from.clientWidth,
        })
      }
      return results
    })
    assert.deepEqual(observations, [
      { width: 360, readable: true, countShown: true, fromShown: true, fromClipped: true },
      { width: 250, readable: true, countShown: true, fromShown: false, fromClipped: false },
      { width: 120, readable: true, countShown: false, fromShown: false, fromClipped: false },
    ])
    assert.equal(await button.getAttribute('title'), label)
  })

  test('opening more stacks or adding closed pills keeps the laptop header on one row', async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    await t.test('open Factory and Unstacked', async t => {
      const { context, box, errors } = await open(browser)
      t.after(() => context.close())
      await visible(pill(box, 'primary'))
      assert.equal((await box.boundingBox()).height, 40)
      for (const id of ['factory', '']) {
        await pill(box, id).click()
        assert.equal(await pill(box, id).getAttribute('aria-expanded'), 'true')
      }
      assert.equal(await box.locator('.tab-stack[data-open]').count(), 3)
      assert.equal((await box.boundingBox()).height, 40, 'three open stacks keep one header row')
      assert.deepEqual(errors, [])
    })
    await t.test('12 extra closed stacks', async t => {
      const { context, box, errors } = await open(browser, { extraStacks: 12 })
      t.after(() => context.close())
      await visible(pill(box, 'primary'))
      assert.equal(await box.locator('.stack-pill[aria-expanded="false"]').count(), 15)
      assert.equal((await box.boundingBox()).height, 40, 'many closed pills keep one header row')
      assert.deepEqual(errors, [])
    })
  })

  test('a chat opened from the rail reveals its closed stack and selected tab', async t => {
    const { page, box } = await fixture(t)
    await sizeSlot(page, 500)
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
    await visible(box.locator('.tab-stack[data-stack-color="green"] > .stack-pill'))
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
            await visible(box.locator(`.tab-stack[data-stack-color="${name.toLowerCase()}"] > .stack-pill[data-group-drop="factory"]`))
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
    const start = await box.locator('.slot-badge').boundingBox()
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

  test('stack names stay full and close buttons follow tab width', async t => {
    const { page, box } = await fixture(t, {
      viewport: { width: 1740, height: 768 },
      titles: ['Compact layout', 'Update the production readiness report', 'Release candidate readiness', 'Rail fixes'],
    })
    const primary = pill(box, 'primary'), second = tab(box, '%2')
    const close = box.locator('[data-close-for="%2"]')
    const reachable = control => control.evaluate(node => getComputedStyle(node).pointerEvents !== 'none')
    assert.ok((await second.boundingBox()).width >= 160)
    assert.ok(await reachable(close))
    const widths = await Promise.all([primary, pill(box, 'factory')].map(button => button.boundingBox().then(box => box.width)))
    await sizeSlot(page, 1366)
    const fourth = tab(box, '%4')
    const narrowWidth = (await fourth.boundingBox()).width
    await fourth.hover()
    assert.equal((await fourth.boundingBox()).width, narrowWidth)
    await page.mouse.move(5, 500)
    await sizeSlot(page, 600)
    assert.equal((await primary.boundingBox()).width, widths[0])
    assert.equal((await second.boundingBox()).width, READABLE_TAB)
    assert.equal((await pill(box, 'factory').boundingBox()).width, widths[1])
    assert.equal(await pill(box, 'factory').getAttribute('title'), ATTENTION_STACK)
    assert.ok(await reachable(box.locator('[data-close-for="%1"]')))
    assert.ok(!await reachable(close))
    const geometry = button => button.evaluate(tab => {
      const { right, width } = tab.getBoundingClientRect()
      const title = tab.querySelector('.pane-tab-name').getBoundingClientRect()
      const css = getComputedStyle(tab)
      const rightPadding = parseFloat(css.paddingInlineStart) + parseFloat(css.borderInlineEndWidth)
      return { width, titleWidth: title.width, gap: right - rightPadding - title.right }
    })
    // Both a long title and the layout's other narrow tab can use the space beside a hidden close button.
    for (const id of ['%2', '%3']) {
      const button = tab(box, id)
      const idle = await geometry(button)
      assert.equal(idle.width, READABLE_TAB)
      assert.ok(idle.gap >= 0 && idle.gap <= 8, `title ends ${idle.gap}px before the normal right padding`)
      await button.hover()
      const hovered = await geometry(button)
      assert.equal(hovered.width, idle.width)
      assert.ok(hovered.titleWidth < idle.titleWidth, 'hover reserves room for the close button')
      assert.ok(await reachable(box.locator(`[data-close-for="${id}"]`)), 'mouse hover exposes the close button')
      await page.mouse.move(5, 500)
    }
    const idle = await geometry(second)
    await page.mouse.move(5, 500)
    await second.focus()
    await page.keyboard.press('Shift')
    assert.ok(await reachable(close))
    const focused = await geometry(second)
    assert.equal(focused.width, idle.width)
    assert.ok(focused.titleWidth < idle.titleWidth)
    await close.click()
    const dialog = page.getByRole('dialog', { name: 'Update the production readiness report', exact: true })
    await visible(dialog.getByRole('alertdialog', { name: /^Close this tab\?/ }))
  })

  test('the pills stay out of the tablet switcher and the noncompact stack row', async t => {
    const { context } = await fixture(t)
    await context.close()
    const browser = await getBrowser()
    t.after(() => browser.close())
    for (const [options, selector] of [
      [{ tablet: true, viewport: { width: 1180, height: 820 } }, '.tablet-shell .group-switch'],
      [{ viewport: { width: 800, height: 768 } }, '.group-row .group-tab'],
    ]) {
      const view = await open(browser, options)
      try {
        await visible(view.page.locator(selector).first())
        assert.equal(await view.page.locator('.stack-pill').count(), 0)
        assert.deepEqual(view.errors, [])
      } finally { await view.context.close() }
    }
  })

  test('a named stack with one short tab reserves a full readable tab', { skip: !BASELINE }, async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    for (const title of ['QA', 'API']) {
      await t.test(title, async t => {
        const fixture = { titles: [title], onlyPrimary: true }
        const before = await open(browser, { ...fixture, dist: path.resolve(BASELINE) })
        t.after(() => before.context.close())
        const after = await open(browser, fixture)
        t.after(() => after.context.close())
        await visible(pill(after.box, 'primary'))
        // 176 px exercises a wrapped strip that cannot hold the regular tab width.
        const widths = [176, ...sweepWidths]
        const [{ rows: baseline }, { rows: candidate }] = await Promise.all([sweep(before.page, 'measure', widths), sweep(after.page, 'active', widths)])
        const early = new Set()
        compareWraps(baseline, candidate, widths, early)
        t.diagnostic(reportWraps(early))
        assert.deepEqual(before.errors, [])
        assert.deepEqual(after.errors, [])
      })
    }
  })

  test('reports every earlier wrap for the six-tab fixture', { skip: !BASELINE, timeout: 240000 }, async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    const widths = Array.from({ length: 1366 - 280 + 1 }, (_, index) => 1366 - index)
    const layouts = await wrapWidths(browser, path.resolve(BASELINE), { widths, readable: true })
    for (const { count, wraps, candidateFirstRow, max } of layouts) {
      assert.equal(max, 80)
      assert.ok(candidateFirstRow < 520, `${count} slot(s): the label can shrink before wrapping`)
      t.diagnostic(`${count} slot(s) — ${reportWraps(wraps)}`)
    }
  })

  test('pills keep their natural width while tabs share the available space', { timeout: 240000 }, async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    for (const count of [1, 2, 3, 4]) {
      await t.test(`${count} slot(s)`, async t => {
        const matrix = { shown: 4, opened: 1, closed: 3, pillSizing: true }
        const view = await open(browser, { count, matrix })
        t.after(() => view.context.close())
        const strips = view.page.locator('.slots > .slot .stack-tabs')
        let slots = 0, capped = 0, badges = 0, scrolling = 0
        for (const total of [4, 2, 8]) {
          for (const closed of [3, 0, 12]) {
            // With zero closed pills, Unstacked is open and holds one of the requested tabs.
            Object.assign(matrix, { shown: closed ? total : total - 1, opened: closed ? 1 : 2, closed })
            await refreshMatrix(view, matrix, count, true)
            for (const viewport of [1024, 1200, 1280, 1366]) {
              await view.page.setViewportSize({ width: viewport, height: 768 })
              const rows = await strips.evaluateAll(elements => elements.map(strip => {
                const tabs = [...strip.querySelectorAll('[role="tab"]')].map(tab => tab.getBoundingClientRect().width)
                const pills = [...strip.querySelectorAll('.stack-pill')].map(pill => {
                  const label = pill.querySelector('.group-name'), badge = pill.querySelector('.stack-badge')
                  const range = document.createRange()
                  range.selectNodeContents(label)
                  const natural = range.getBoundingClientRect().width
                  const css = getComputedStyle(pill)
                  const insets = [css.paddingLeft, css.paddingRight, css.borderLeftWidth, css.borderRightWidth]
                    .reduce((sum, value) => sum + parseFloat(value), 0)
                  const badgeWidth = badge ? badge.getBoundingClientRect().width + parseFloat(css.columnGap) : 0
                  return { name: label.textContent, natural, label: label.getBoundingClientRect().width,
                    whole: pill.getBoundingClientRect().width, insets: insets + badgeWidth,
                    badge: !!badge, badgeClipped: badge && badge.scrollWidth > badge.clientWidth + 1 }
                })
                return { tabs, pills, overflowing: strip.scrollWidth > strip.clientWidth + 1,
                  min: parseFloat(getComputedStyle(strip).getPropertyValue('--stack-tab-min')) }
              }))
              assert.equal(rows.length, count)
              for (const [index, row] of rows.entries()) {
                const label = `${viewport}px, ${total} tabs, ${closed} closed, slot ${index + 1}`
                assert.equal(row.tabs.length, total, label)
                assert.equal(row.pills.length, matrix.opened + closed, label)
                for (const pill of row.pills) {
                  const expected = Math.min(120, pill.natural)
                  assert.ok(Math.abs(pill.label - expected) <= 1, `${label}: ${pill.name} shows ${pill.label}px of ${expected}px`)
                  assert.ok(Math.abs(pill.whole - (expected + pill.insets)) <= 1, `${label}: ${pill.name} and badge fit`)
                  assert.ok(!pill.badgeClipped, `${label}: ${pill.name} badge fits`)
                  if (pill.natural > 121) capped++
                  if (pill.badge) badges++
                }
                assert.ok(Math.max(...row.tabs) - Math.min(...row.tabs) <= 0.1, `${label}: tab widths ${row.tabs}`)
                assert.ok(row.tabs.every(width => width >= row.min - 0.1), label)
                if (row.overflowing) {
                  assert.ok(row.tabs.every(width => Math.abs(width - row.min) <= 0.1), `${label}: scroll begins at minimum width`)
                  scrolling++
                }
                slots++
              }
            }
          }
        }
        assert.ok(capped && badges && scrolling, 'the matrix exercises capped names, badges and scrolling')
        assert.deepEqual(view.errors, [])
        t.diagnostic(`${slots} slot checks, ${capped} capped names, ${badges} badges, ${scrolling} scrolling rows`)
      })
    }
  })

  test('the full stack matrix wraps only when a readable tab cannot share the toolbar row', { skip: !BASELINE, timeout: 540000 }, async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    const cases = [2, 8].flatMap(shown =>
      [1, 2, 3, 4].flatMap(opened => [0, 3, 12].map(closed => ({ shown, opened, closed }))))
    for (const count of [1, 2, 3, 4]) {
      await t.test(`${count} slot(s)`, async t => {
        const matrix = { shown: 2, opened: 1, closed: 0 }
        const before = await open(browser, { count, matrix, dist: path.resolve(BASELINE) })
        t.after(() => before.context.close())
        const after = await open(browser, { count, matrix })
        t.after(() => after.context.close())
        const early = new Set()
        for (const { shown, opened, closed } of cases) {
          Object.assign(matrix, { shown, opened, closed })
          await Promise.all([refreshMatrix(before, matrix, count, false), refreshMatrix(after, matrix, count, true)])
          const [{ rows: baseline }, { rows: candidate }] = await Promise.all([sweep(before.page), sweep(after.page, 'active')])
          compareWraps(baseline, candidate, sweepWidths, early)
        }
        t.diagnostic(`${cases.length * count * sweepWidths.length} paired header heights and shown-tab visibility checks`)
        t.diagnostic(reportWraps(early))
        assert.deepEqual(before.errors, [])
        assert.deepEqual(after.errors, [])
      })
    }
  })

  test('the shown-tab title matrix keeps the same readable reserve for each name length', { skip: !BASELINE, timeout: 240000 }, async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    for (const count of [1, 2, 3, 4]) {
      await t.test(`${count} slot(s)`, async t => {
        const matrix = { shown: 1, opened: 1, closed: 0, titleLength: 2 }
        const before = await open(browser, { count, matrix, dist: path.resolve(BASELINE) })
        t.after(() => before.context.close())
        const after = await open(browser, { count, matrix })
        t.after(() => after.context.close())
        const early = new Set()
        for (const shown of [1, 2, 8]) {
          for (const titleLength of [2, 12, 40]) {
            Object.assign(matrix, { shown, titleLength })
            await Promise.all([refreshMatrix(before, matrix, count, false), refreshMatrix(after, matrix, count, true)])
            const [{ rows: baseline }, { rows: candidate }] = await Promise.all([sweep(before.page), sweep(after.page, 'active')])
            compareWraps(baseline, candidate, sweepWidths, early)
          }
        }
        assert.deepEqual(before.errors, [])
        assert.deepEqual(after.errors, [])
        t.diagnostic(`${9 * count * sweepWidths.length} paired intrinsic, wrap and active visibility checks`)
        t.diagnostic(reportWraps(early))
      })
    }
  })

  test('shrinking and growing keeps each visible header control clickable', { timeout: 240000, concurrency: 3 }, async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    const fixtures = [
      { count: 4 },
      { count: 3 },
      { count: 1, openStacks: ['factory', ''] },
      { count: 2 },
      { count: 1 },
    ]
    // Start the layouts with the most controls first. Each layout has its own browser context.
    await Promise.all(fixtures.map(({ count, openStacks }) => t.test(`${count} slots, ${1 + (openStacks?.length ?? 0)} open`, async t => {
      // Each synthetic slot needs to remain inside the viewport for elementFromPoint.
      const view = await open(browser, { count, openStacks, viewport: { width: Math.min(count, 3) * 1400 + 100, height: 768 } })
      try {
        await visible(view.page.locator('.slots > .slot').nth(count - 1).locator('.stack-tabs'))
        const { rows, points } = await sweep(view.page, 'controls')
        for (const row of rows) for (const [width, height] of row) {
          assert.ok(height <= 80, `${width}px: ${height}px`)
          if (width >= (count === 1 ? 1064 : 1112)) assert.equal(height, 40)
        }
        const { points: hovered } = await sweep(view.page, 'hover')
        assert.ok(points.rest > 0 && points.focus > 0)
        assert.equal(hovered.hover, points.focus, 'every hidden close button is tested on focus and hover')
        t.diagnostic(`${JSON.stringify({ ...points, hover: hovered.hover })} center and edge hit checks`)
        assert.deepEqual(view.errors, [])
      } finally { await view.context.close() }
    })))
  })
}

module.exports = { mockStacks, open, wrapWidths, pill, tab, WIDE }
