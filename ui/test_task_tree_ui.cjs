// Run from ui/: DIST=<build> node test_task_tree_ui.cjs. Every request goes through a fixture.
const { strict: assert } = require('node:assert')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const taskName = 'B446 Task tree'
const reviewName = 'B446 review'
const workerName = 'B446 server'
const separateName = 'B447 Settings'
const doneName = 'B300 Cleanup'
const settingsLabel = 'Close done tasks after 24 hours untouched'
const replyDigest = 'a'.repeat(64)
const nextDigest = 'b'.repeat(64)
const closeDigest = 'c'.repeat(64)

function fixture(id = '%1', thread = 'root-thread') {
  const make = (id, name, fields) => ({
    id, pane_name: name, agent: 'claude', dir: '/fixture/tether', tmux_session: '$1', state: 'Idle', writable: true,
    label: `Tether:0.${id.slice(1)}`, group: 'tree', thread: `thread-${id}`, approval: null, ...fields,
  })
  const child = { task: id, task_depth: 1 }
  return {
    'autonomy/review': emptyApiFixtures['autonomy/review'],
    catalog: { commands: [], plugins: [], mcp: [], note: '' },
    reminders: emptyApiFixtures.reminders,
    undo: emptyApiFixtures.undo,
    sessions: [
      make(id, taskName, { thread, state: 'Working' }),
      make('%81', separateName, { helper: true, owner: id, from: { pane: id, name: taskName, live: true } }),
      make('%82', workerName, { ...child, group: 'bugs', task_role: 'Worker', state: 'Working' }),
      make('%83', 'B446 advisor', { ...child, task_role: 'Advisor' }),
      make('%84', 'B446 second advisor', { ...child, task_role: 'Second advisor' }),
      make('%85', 'B446 server review', { ...child, task_depth: 2, task_role: "Worker's review" }),
      make('%86', reviewName, { ...child, task_role: 'Review', state: 'Approval', since: 200,
        approval: { id: 'approval-digest', text: 'Apply the task tree changes?', actionable: true, options: [{ id: 1, text: 'Yes, apply' }, { id: 2, text: 'No' }] } }),
      make('%87', doneName, { done: true, done_mark: true, done_by: 'user' }),
      make('%88', 'B401 Sidebar fix', { group: 'bugs' }),
      make('%90', 'Scratch', { tmux_session: '$2', label: 'scratch', group: undefined }),   // a single-tab session
    ],
    default_thread: thread,
    groups: { $1: [{ id: 'tree', name: 'Task tree', project: '' }, { id: 'bugs', name: 'Tether bugs', project: '' }] },
  }
}

function plan(listing) {
  const [root] = listing.sessions
  const children = listing.sessions.filter(pane => pane.task === root.id).map(pane => ({
    pane: pane.id, thread: pane.thread, name: pane.pane_name, role: pane.task_role,
    state: pane.state === 'Approval' ? 'needs' : pane.state === 'Working' ? 'working' : 'idle',
    undo: pane.agent !== 'antigravity',
  }))
  return { plan: closeDigest, task: { pane: root.id, name: root.pane_name, undo: root.agent !== 'antigravity' }, idle: children.filter(child => child.state === 'idle'), working: children.filter(child => child.state !== 'idle') }
}

const apiFixture = {
  footer: { observed: true, model: 'Opus', mode: 'default', notices: [] },
  host: { name: 'Test server', office: false },
  update: { current: '0.0.0', latest: '0.0.0', available: false },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'side-shells': { shells: [] },
  'codex-runs': { pane: '%1', running: 0, runs: [] },
  'projects/backlog': { text: '' },
  'work/board': { projects: [], items: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  usage: { claude: null, codex: null },
}
const mime = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.png': 'image/png', '.svg': 'image/svg+xml', '.woff2': 'font/woff2' }
async function main() {
  const browser = await getBrowser({ local: true })
  const context = browser.contexts()[0]
  const page = await context.newPage()
  const listing = fixture()
  const writes = []
  const errors = []
  const prefs = prefsStore({ prefs: { task_auto_close: false, uiUsage: false } })
  let staleAnswer = true
  let staleClose = true
  const dist = path.resolve(process.env.DIST || 'dist')
  const origin = 'http://127.0.0.1:9876'
  const loadFixture = async page => {
    page.setDefaultTimeout(8000)
    page.on('pageerror', error => errors.push(error.stack))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const req = route.request(), url = new URL(req.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        const pane = listing.sessions.find(item => item.id === url.searchParams.get('session')) ?? listing.sessions[0]
        if (req.method() !== 'GET') {
          const body = req.postDataJSON()
          writes.push({ endpoint, body })
          if (endpoint === 'task-tree/answer' && staleAnswer) return route.fulfill({ status: 409, json: { error: 'The helper’s question changed.' } })
          if (endpoint === 'ask-answer') return route.fulfill({ json: { status: 'submitted' } })
          if (endpoint === 'task-tree/close' && staleClose) {
            staleClose = false
            listing.sessions.find(pane => pane.id === '%84').state = 'Working'
            return route.fulfill({ status: 409, json: { error: 'The helpers changed. Review the list again.' } })
          }
          if (endpoint === 'prefs') return route.fulfill({ json: prefs.post(body) })
          return route.fulfill({ json: { ok: true, accepted: true } })
        }
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        if (endpoint === 'sessions') return route.fulfill({ json: listing })
        if (endpoint === 'prefs') return route.fulfill({ json: prefs.get() })
        if (endpoint === 'task-tree/close-plan') return route.fulfill({ json: plan(listing) })
        if (endpoint === 'chat') return route.fulfill({ json: { messages: [], busy: false, thread: pane.thread,
          agent: pane.agent, writable: true, session: pane.id, earlier: 0, limit: 100, state: pane.state, approval: null } })
        return route.fulfill({ json: apiFixture[endpoint] ?? {} })
      }
      const asset = url.pathname === '/chat/' ? 'index.html' : url.pathname.slice('/chat/'.length)
      if (!url.pathname.startsWith('/chat/') || asset === 'sw.js' || path.resolve(dist, asset) !== path.join(dist, asset)) return route.abort('blockedbyclient')
      try { return route.fulfill({ body: await fs.readFile(path.join(dist, asset)), contentType: mime[path.extname(asset)] }) }
      catch { return route.fulfill({ status: 404, body: '' }) }
    })
    await page.addInitScript(() => {
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', sideMode: 'sessions', voiceOff: true, uiUsage: false }))
    })
  }
  await loadFixture(page)
  const openOn = async (target, id, width, reducedMotion) => {
    prefs.post({ changes: { selected: id } })
    if (target.url().startsWith(origin)) {
      await target.evaluate(() => {
        for (const key of Object.keys(localStorage)) if (key.startsWith('tmux-chat.prefs.queue.')) localStorage.removeItem(key)
        return new Promise(resolve => { const r = indexedDB.deleteDatabase('tether-prefs'); r.onsuccess = r.onerror = r.onblocked = () => resolve() })
      })
    }
    await target.emulateMedia({ reducedMotion })
    await target.setViewportSize({ width, height: 800 })
    await target.goto(`${origin}/chat/?session=${encodeURIComponent(id)}`)
    await target.locator(`.chat-panel[data-pane="${id}"] .task-chips`).waitFor()
  }
  const open = (id = '%1', width = 1280, reducedMotion = 'reduce') => openOn(page, id, width, reducedMotion)
  const panel = page.locator('.chat-panel')
  const tasks = () => page.getByRole('tablist', { name: /^Tasks in/ })
  const chips = () => panel.getByRole('tablist', { name: `Tabs in ${taskName}` })
  const side = () => page.locator('.sidebar')
  const write = (endpoint) => writes.filter(item => item.endpoint === endpoint).at(-1)?.body
  const assertFocus = async (locator) => assert(await locator.evaluate(node => document.activeElement === node))
  const assertHelperLayout = async (sidebar, compact = false) => {
    const group = sidebar.locator('.task-fold.open .task-kids')
    const needs = group.getByRole('button', { name: /B446 review, Review, needs you/ })
    await needs.waitFor()
    assert.equal(await sidebar.locator('.task-branch .task-row.needs').count(), 1)
    assert.equal(await needs.locator('..').evaluate(row => row.classList.contains('needs')), true)
    assert.deepEqual(await group.evaluate(node => {
      const style = getComputedStyle(node)
      return [style.backgroundColor, style.borderLeftWidth]
    }), ['rgba(0, 0, 0, 0)', compact ? '0px' : '1px'])
    for (const helper of ['B446 second advisor', 'B446 server review']) {
      const row = group.getByRole('button', { name: new RegExp(`^${helper},`) })
      assert(await row.evaluate((button, compact) => {
        const name = button.querySelector('.pane-child-name')
        const role = button.querySelector('.task-role')
        if (compact) return name.nextElementSibling === role && name.parentElement.matches('.compact-helper-name')
          && getComputedStyle(name).textOverflow === 'ellipsis'
        return name.clientWidth > role.clientWidth && getComputedStyle(role).textOverflow === 'ellipsis'
      }, compact), `${helper}: the name and role fit their row`)
    }
  }
  const assertCloseLayout = async (dialog, count) => {
    const idle = dialog.getByRole('list', { name: 'Close with the task' })
    await idle.getByText('B446 advisor', { exact: false }).waitFor()
    const working = dialog.getByRole('group', { name: 'Still working (stay open as separate tasks)' })
    const checkboxes = await working.getByRole('checkbox').all()
    assert.equal(checkboxes.length, count)
    for (const checkbox of checkboxes) {
      assert.equal(await checkbox.isChecked(), false)
      const box = await checkbox.boundingBox()
      assert(box.width >= 24 && box.height >= 24, 'Each checkbox has a 24 × 24 px target')
    }
    assert.equal(await dialog.evaluate(node => getComputedStyle(node).paddingInlineStart), '16px')
    assert(await dialog.getByRole('heading').evaluate(node => {
      const title = getComputedStyle(node)
      return (title.fontFamily.includes('sans-serif') || title.fontFamily === 'system-ui') && title.fontSize === '13.5px'
    }), 'The heading uses the compact UI type')
  }
  const waitChoice = (id) => page.locator(`.chat-panel[data-pane="${id}"] .task-chips [data-chip="${id}"][aria-selected=true]`).waitFor()
  const waitWriteOn = (target, endpoint) => target.waitForResponse(response => new URL(response.url()).pathname === '/mobile/api/' + endpoint && response.request().method() === 'POST')
  const runTouchTail = async (page, width) => {
    const tablet = width >= 744
    const open = async (id = '%1', at = width, reducedMotion = 'reduce') => {
      await openOn(page, id, at, reducedMotion)
      await page.locator(at >= 744 ? '.app-shell.tablet-shell' : '.app-shell.phone-tabs').waitFor()
      assert(await page.evaluate(() => matchMedia('(hover: none)').matches), 'Touch coverage keeps hover off')
    }
    const panel = page.locator('.chat-panel')
    const chips = () => panel.getByRole('tablist', { name: `Tabs in ${taskName}` })
    const side = () => page.locator('.app-shell > .sidebar')
    const drawer = page.getByRole('dialog', { name: 'Sessions' })
    const close = page.getByRole('dialog', { name: 'Close B446 Task tree?' })
    const waitWrite = endpoint => waitWriteOn(page, endpoint)
    const reviewPane = listing.sessions.find(pane => pane.id === '%86')
    reviewPane.state = 'Idle'
    reviewPane.approval = null
    await open('%1', 320, 'no-preference')
    assert.equal(await chips().evaluate(node => node.scrollLeft), 0, 'Main stays in view when all helpers are quiet')
    Object.assign(listing.sessions.find(pane => pane.id === '%85'), { escalated: true, since: 230 })
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await page.waitForFunction(() => {
      const chip = document.querySelector('.task-chips [data-chip="%85"]')
      const strip = chip?.parentElement
      if (!chip || !strip || !chip.getAttribute('aria-label').includes('needs you')) return false
      const tab = chip.getBoundingClientRect(), box = strip.getBoundingClientRect()
      return tab.left >= box.left && tab.right <= box.right
    })

    // Active only keeps the task and its working or escalated helpers in view.
    listing.sessions[0].state = 'Idle'
    await open()
    const overlayPanel = tablet && width < 1024
    const toggleOverlay = () => page.locator('.tablet-rail-panel button').tap()
    if (overlayPanel) await toggleOverlay()
    await side().getByRole('button', { name: 'Active only' }).tap()
    if (overlayPanel) await toggleOverlay()
    if (tablet) {
      const bugsPill = page.locator('.stack-pill[data-group-drop="bugs"]')
      if (await bugsPill.getAttribute('aria-expanded') !== 'true') await bugsPill.tap()
      await page.getByRole('tab', { name: /B401 Sidebar fix, Task, idle/ }).tap()
    } else {
      await panel.getByRole('button', { name: /^Tether bugs, 1 tab/ }).tap()
    }
    if (overlayPanel) await toggleOverlay()
    await side().locator('button[data-select-pane="%88"][aria-current="page"]').waitFor()
    assert.equal(await side().locator('button[data-select-pane="%82"]').isVisible(), true)
    assert.equal(await side().getByRole('button', { name: /B446 server review, Worker's review, needs you/ }).isVisible(), true)
    assert.equal(await side().locator('button[data-select-pane="%83"]').count(), 0)
    await side().getByRole('button', { name: 'Show 5 quiet tabs' }).tap()
    assert.equal(await side().locator('button[data-select-pane="%83"]').isVisible(), true)

    const nonUndo = listing.sessions.find(pane => pane.id === '%83')
    nonUndo.agent = 'antigravity'
    await open()
    const treePill = page.locator('.stack-pill[data-group-drop="tree"]')
    if (await treePill.count() && await treePill.getAttribute('aria-expanded') !== 'true') await treePill.tap()
    await page.locator('[data-close-for="%1"]').tap()
    const irreversible = close.getByRole('group', { name: 'Cannot be undone' })
    const optIn = irreversible.getByRole('checkbox', { name: /B446 advisor/ })
    await optIn.waitFor()
    assert.equal(await optIn.isChecked(), false, 'An idle tab without Undo requires opt-in')
    assert.equal(await close.getByRole('list', { name: 'Close with the task' }).getByText('B446 advisor', { exact: false }).count(), 0)
    const confirm = close.getByRole('button', { name: 'Close', exact: true }).last()
    await Promise.all([waitWrite('task-tree/close'), confirm.tap()])
    assert.deepEqual(write('task-tree/close').close_also, [])
    assert(!write('task-tree/close').close_idle.includes('%83'))
    assert(write('task-tree/close').close_idle.includes('%84'), 'Other idle tabs with Undo still close')
    await close.waitFor({ state: 'hidden' })

    await page.locator('[data-close-for="%1"]').tap()
    await optIn.press('Space')
    await Promise.all([waitWrite('task-tree/close'), confirm.tap()])
    assert.deepEqual(write('task-tree/close').close_also, ['%83'], 'An idle tab without Undo closes after opt-in')
    assert(!write('task-tree/close').close_idle.includes('%83'))
    await close.waitFor({ state: 'hidden' })

    listing.sessions[0].agent = 'antigravity'
    nonUndo.state = 'Working'
    await open('%1', 320)
    await page.getByRole('button', { name: /^Open sessions/ }).tap()
    await drawer.getByRole('button', { name: `Close ${taskName}`, exact: true }).tap()
    const rootWarning = close.getByText(`You cannot undo closing ${taskName}.`, { exact: true })
    await rootWarning.waitFor()
    assert.equal(await optIn.isChecked(), false, 'A working tab without Undo also requires opt-in')
    const [groupBox, warningBox, buttonBox, checkBox] = await Promise.all([irreversible.boundingBox(), rootWarning.boundingBox(), confirm.boundingBox(), optIn.boundingBox()])
    for (const box of [groupBox, warningBox]) assert(box.x >= 0 && box.x + box.width <= 320, 'The 320 px viewport contains the warning and checks')
    assert(warningBox.y + warningBox.height <= buttonBox.y, 'The root warning sits above the buttons')
    assert(checkBox.width >= 24 && checkBox.height >= 24, 'The checkbox has a 24 × 24 px target')
    assert.equal(await confirm.evaluate(node => document.getElementById(node.getAttribute('aria-describedby')).textContent), `You cannot undo closing ${taskName}.`)
    await close.getByRole('button', { name: 'Cancel' }).focus()
    await page.keyboard.press('Shift+Tab')
    await assertFocus(optIn)
    await page.keyboard.press('Space')
    assert.equal(await optIn.isChecked(), true)
    await Promise.all([waitWrite('task-tree/close'), confirm.tap()])
    assert.equal(write('task-tree/close').pane, '%1')
    assert.deepEqual(write('task-tree/close').close_also, ['%83'])
    assert(!write('task-tree/close').close_idle.includes('%83'))
    await close.waitFor({ state: 'hidden' })

    await open()
    await page.locator(tablet ? '.tablet-rail' : '.sidebar').getByRole('button', { name: 'Settings', exact: true }).tap()
    await page.getByRole('searchbox', { name: 'Search settings' }).fill(settingsLabel)
    await page.getByText('Tasks with a tab that cannot be undone, such as Antigravity, stay open.', { exact: false }).waitFor()
    console.log(`Task tree at ${width}px touch: Active only, no-Undo opt-in and auto-close setting pass (${tablet ? 'tablet shell' : 'phone layout'})`)
  }
  const waitWrite = endpoint => waitWriteOn(page, endpoint)
  async function checkHelperBridgeMismatch() {
    const worker = listing.sessions.find(pane => pane.id === '%82')
    const saved = { ...worker }
    const askBridge = { id: 'old-ask', nonce: 'old-nonce', expires: 2000000000, idle: 60,
      questions: [{ question: 'Which layout?', header: 'Layout', options: [{ label: 'Columns' }] }] }
    Object.assign(worker, { state: 'Input needed', attention: { id: askBridge.id, reason: 'prompt', askBridge },
      answer_digest: replyDigest })
    try {
      for (const width of [320, 1280]) {
        await open('%1', width)
        const helper = page.getByRole('region', { name: `${workerName} needs you` })
        const status = helper.getByRole('status')
        await status.waitFor()
        assert.equal(await status.textContent(), 'Tether is updating. Wait a minute, then reload this page to answer.')
        assert.equal(await helper.locator('button:not(.task-answer-open), input, textarea').count(), 0)
        assert(await helper.evaluate(node => node.scrollWidth <= node.clientWidth))
        assert.deepEqual(errors, [])
      }
      console.log('Helper bridge mismatch at 320 and 1280 px: the status replaces answer controls.')
    } finally {
      Object.assign(worker, saved, { attention: undefined, answer_digest: undefined })
    }
  }
  async function checkHelperAsk() {
    const worker = listing.sessions.find(pane => pane.id === '%82')
    const question = 'Which layout should I use?'
    const saved = { ...worker }
    for (const width of [320, 1280]) {
      const previewText = width === 320 ? 'A   | B\n' + '-'.repeat(240) : '設定  | Name\n' + '項目 | '.repeat(90)
      const askBridge = { id: 'helper-ask', nonce: `ask-${width}`, kind: 'ask', waiting: 1, agent: null, choices: [],
        questions: [{ question, options: [{ label: 'Columns', preview: previewText }, { label: 'List' }] }] }
      Object.assign(worker, { state: 'Input needed', attention: { reason: 'prompt', askBridge }, answer_digest: undefined })
      await open('%1', width)
      const helper = page.getByRole('region', { name: `${workerName} needs you` })
      const preview = helper.getByRole('region', { name: 'Preview: Columns' })
      assert.equal(await preview.textContent(), previewText)
      await preview.focus()
      const dimensions = await preview.evaluate(el => ({
        focused: document.activeElement === el, content: el.scrollWidth, box: el.clientWidth,
        row: el.parentElement.clientWidth, card: el.closest('.task-answer').clientWidth,
      }))
      assert(dimensions.focused && dimensions.content > dimensions.box && dimensions.box <= dimensions.card && dimensions.row <= dimensions.card,
        `Helper preview at ${width}px: ${JSON.stringify(dimensions)}`)
      assert(await helper.getByRole('button', { name: `Open ${workerName}` }).isVisible())
      if (process.env.SHOTS) {
        await fs.mkdir(process.env.SHOTS, { recursive: true })
        await helper.screenshot({ path: path.join(process.env.SHOTS, `helper-ask-${width}.png`) })
      }
      const option = helper.getByRole('button', { name: 'Columns' })
      assert(await option.evaluate(el => !!document.getElementById(el.getAttribute('aria-describedby'))))
      await option.focus()
      await Promise.all([waitWrite('ask-answer'), page.keyboard.press('Enter')])
      const { requestId, ...posted } = write('ask-answer')
      assert(requestId)
      assert.deepEqual(posted, { session: worker.id, thread: worker.thread, id: askBridge.id, nonce: askBridge.nonce,
        choice: 'answer', answers: { [question]: 'Columns' } })
      await helper.getByText(`Sent to ${workerName}.`).waitFor()
    }
    Object.assign(worker, saved, { attention: undefined })
    console.log('Helper ask at 320 and 1280 px: preview fits and keyboard answer posts the option label.')
  }
  try {
    await checkHelperBridgeMismatch()
    if (process.env.PART === 'bridge-mismatch') return
    await checkHelperAsk()
    if (process.env.PART === 'helper-ask') return
    await open()
    assert.equal(await tasks().getByRole('tab').count(), 3, 'Only the three roots in this stack')
    const parent = tasks().getByRole('tab', { name: /B446 Task tree, Task, needs you, 5 helpers/ })
    assert.equal(await parent.getAttribute('aria-selected'), 'true')
    const controlsId = await parent.getAttribute('aria-controls')
    assert.ok(controlsId && await page.locator(`[id="${controlsId}"]`).locator('.chat-panel[data-pane="%1"]').count() === 1)
    assert.equal(await tasks().getByRole('tab', { name: /B447 Settings, from B446 Task tree/ }).count(), 1, 'Legacy helper flag does not hide a separate task')
    // B474: the visible label is the source's backlog id; the full name stays in the tooltip and the accessible name.
    const tabItem = tasks().getByRole('tab', { name: /B447 Settings/ })
    assert.equal((await tabItem.locator('.task-from').innerText()).trim(), 'from B446')
    assert.match(await tabItem.getAttribute('title'), new RegExp(`from ${taskName}`))
    const sideFrom = side().locator('.task-row', { hasText: separateName }).locator('.task-from')
    assert.equal((await sideFrom.innerText()).trim(), 'from B446')
    assert.equal(await sideFrom.getAttribute('title'), `Started by ${taskName}`)
    assert.equal(await tasks().locator('[tabindex="0"]').count(), 1)
    await parent.focus()
    await parent.press('ArrowRight')
    await assertFocus(tasks().getByRole('tab', { name: /B447 Settings/ }))
    const main = chips().getByRole('tab', { name: /Main/ })
    const review = chips().getByRole('tab', { name: /B446 review, Review, needs you/ })
    await main.focus()
    await main.press('ArrowLeft')
    await assertFocus(review)
    assert.equal(await chips().locator('[tabindex="0"]').count(), 1)
    await review.press('Home')
    await assertFocus(main)
    await main.press('End')
    await review.press('Enter')
    await waitChoice('%86')
    assert.equal(await parent.getAttribute('aria-selected'), 'true')
    await page.waitForFunction(() => document.activeElement?.getAttribute('data-chip') === '%86')
    await chips().getByRole('tab', { name: /Main/ }).click()

    const fold = side().getByRole('button', { name: `Fold helpers of ${taskName}` })
    await fold.waitFor()
    assert.equal(await fold.getAttribute('aria-expanded'), 'true')
    const foldId = await fold.getAttribute('aria-controls')
    const childFold = side().locator(`[id="${foldId}"]`)
    assert.equal(await childFold.evaluate(node => getComputedStyle(node).transitionDuration), '0s')
    assert.equal(await childFold.getByRole('button', { name: /B446 server review, Worker's review, idle/ }).count(), 1)
    await assertHelperLayout(side(), true)
    await fold.click()
    assert.equal(await childFold.getAttribute('inert'), '')
    assert.equal(await side().getByRole('img', { name: 'B446 advisor, Advisor, idle' }).getAttribute('title'), 'B446 advisor, Advisor, idle')
    assert.equal(await side().getByRole('img', { name: 'B446 review, Review, needs you' }).count(), 1)
    const done = side().getByRole('button', { name: 'Done 1' })
    assert.equal(await done.getAttribute('aria-expanded'), 'false')
    const selectedRow = id => side().locator(`button[data-select-pane="${id}"][aria-current="page"]`)
    const rowButton = selectedRow('%1')
    await rowButton.focus()
    await page.keyboard.press('Tab')
    const folded = side().getByRole('button', { name: `Show helpers of ${taskName}` })
    await assertFocus(folded)
    const tooltip = side().getByRole('tooltip')
    assert.equal(await tooltip.isVisible(), true)
    assert.match(await tooltip.innerText(), /B446 advisor, Advisor, idle/)
    assert.match(await tooltip.innerText(), /B446 review, Review, needs you/)
    assert.equal(await folded.getAttribute('aria-describedby'), await tooltip.getAttribute('id'))
    await tooltip.hover()
    await page.keyboard.press('Escape')
    await assertFocus(folded)
    assert.equal(await tooltip.isVisible(), false)
    await rowButton.focus()
    assert.equal(await tooltip.isVisible(), true)
    assert.equal(await rowButton.getAttribute('aria-describedby'), await tooltip.getAttribute('id'))
    await page.keyboard.press('Alt+ArrowDown')
    await assertFocus(selectedRow('%81'))
    await page.keyboard.press('Alt+ArrowDown')
    await assertFocus(selectedRow('%88'))
    await page.keyboard.press('Alt+ArrowUp')
    await assertFocus(selectedRow('%81'))
    await page.keyboard.press('Alt+ArrowUp')
    await assertFocus(selectedRow('%1'))
    await page.keyboard.press('Escape')
    await done.click()
    await side().getByRole('button', { name: `${doneName}, Task, Done by you` }).waitFor()

    const card = page.getByRole('region', { name: 'B446 review needs you' })
    await Promise.all([waitWrite('approval'), card.getByRole('button', { name: 'Yes, apply' }).click()])
    assert.deepEqual(write('approval'), { session: '%86', thread: 'thread-%86', approval: 'approval-digest', choice: 1 })
    const worker = listing.sessions.find(pane => pane.id === '%82')
    Object.assign(worker, { state: 'Idle', ask: { next: 'Which test should I run?', since: 220, kind: 'reply' }, answer_digest: replyDigest })
    await open()
    const areas = page.locator('.task-answer')
    assert.match(await areas.first().textContent(), /B446 server needs you/)
    const answer = page.getByRole('textbox', { name: 'Answer B446 server' })
    await answer.fill('Run the small test')
    await Promise.all([waitWrite('task-tree/answer'), answer.press('Enter')])
    assert.deepEqual(write('task-tree/answer'), { pane: '%82', thread: 'thread-%82', digest: replyDigest, text: 'Run the small test' })
    await page.getByRole('alert').getByText('The helper’s question changed.').waitFor()
    assert.equal(await answer.inputValue(), 'Run the small test')
    staleAnswer = false
    Object.assign(worker, { ask: { next: 'Which checks should I run?', since: 221, kind: 'reply' }, answer_digest: nextDigest })
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await page.getByText('Which checks should I run?', { exact: false }).waitFor()
    const changedDraft = page.locator('.task-draft-change').filter({ hasText: 'The question changed. Check your answer, then send it again.' })
    await changedDraft.waitFor()
    assert.equal(await changedDraft.getAttribute('aria-live'), 'polite')
    const priorSends = writes.filter(item => item.endpoint === 'task-tree/answer').length
    await answer.press('Enter')
    assert.equal(await answer.inputValue(), 'Run the small test')
    assert.equal(writes.filter(item => item.endpoint === 'task-tree/answer').length, priorSends)
    await Promise.all([waitWrite('task-tree/answer'), answer.press('Enter')])
    assert.deepEqual(write('task-tree/answer'), { pane: '%82', thread: 'thread-%82', digest: nextDigest, text: 'Run the small test' })
    await page.getByText('Sent to B446 server.').waitFor()

    const newDigest = 'd'.repeat(64)
    Object.assign(worker, { ask: { next: 'Which group?', since: 222, kind: 'reply' }, answer_digest: newDigest })
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await page.getByText('Which group?', { exact: false }).waitFor()
    await answer.fill('The first group')
    Object.assign(worker, { ask: { next: 'Which checks now?', since: 223, kind: 'reply' }, answer_digest: replyDigest })
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await changedDraft.waitFor()
    const send = page.getByRole('button', { name: 'Send to B446 server' })
    await send.click()
    assert.equal(writes.filter(item => item.endpoint === 'task-tree/answer').length, priorSends + 1)
    await Promise.all([waitWrite('task-tree/answer'), send.click()])
    assert.deepEqual(write('task-tree/answer'), { pane: '%82', thread: 'thread-%82', digest: replyDigest, text: 'The first group' })

    const dialog = page.locator('dialog[open].sheet').last()
    // B474: ••• shows on hover, keyboard focus and the open row, so a mouse user points at the row first.
    const openActions = async name => {
      const actions = side().locator(`button[aria-label="Actions for ${name}"]`)   // getByRole skips hidden buttons
      const row = actions.locator('xpath=..')
      if (!await actions.isVisible()) {
        await row.hover()
        assert(await actions.isVisible(), `Hover shows the actions of ${name}`)
      }
      await actions.click()
    }
    await page.mouse.move(0, 0)
    const separateActions = side().locator(`button[aria-label="Actions for ${separateName}"]`)
    assert.equal(await separateActions.isVisible(), false, 'A row that is not open hides its ••• until hover or focus')
    await separateActions.locator('xpath=..').locator('.task-row-main').focus()
    assert(await separateActions.isVisible(), 'Keyboard focus on the row shows its •••')
    const actionsBox = await separateActions.boundingBox()
    assert(actionsBox.width >= 24 && actionsBox.height >= 24, 'The row actions button has a 24 × 24 px target')
    await page.evaluate(() => document.activeElement?.blur())
    assert(await side().locator('button[aria-label="Actions for stack Task tree"]').isVisible(), 'Mouse: the open stack keeps its ••• with the pointer and focus elsewhere')
    assert.equal(await side().locator('button[aria-label="Actions for stack Tether bugs"]').isVisible(), false, 'Mouse: another stack hides its •••')
    await openActions(separateName)
    await dialog.getByRole('button', { name: 'Move into task…' }).click()
    assert.equal(await dialog.getByRole('button', { name: /B401 Sidebar fix/ }).count(), 0)
    await Promise.all([waitWrite('task-tree/move'), dialog.getByRole('button', { name: taskName }).click()])
    assert.deepEqual(write('task-tree/move'), { pane: '%81', thread: 'thread-%81', into: '%1', into_thread: 'root-thread' })
    await dialog.waitFor({ state: 'hidden' })
    await openActions(reviewName)
    await dialog.getByRole('button', { name: 'Move out of task' }).waitFor()
    // A tab inside a task is a helper there and cannot be the coordinator (server: coordinator._claim).
    assert.equal(await dialog.getByRole('button', { name: /^Coordinator…/ }).count(), 0)
    await Promise.all([waitWrite('task-tree/move'), dialog.getByRole('button', { name: 'Move out of task' }).click()])
    assert.deepEqual(write('task-tree/move'), { pane: '%86', thread: 'thread-%86', into: null, into_thread: null })
    await dialog.waitFor({ state: 'hidden' })
    const rootRow = side().getByRole('button', { name: /^B446 Task tree, Task/ })
    await Promise.all([waitWrite('task-tree/move'), side().getByRole('button', { name: /B447 Settings, from B446 Task tree, Task/ }).dragTo(rootRow)])
    assert.deepEqual(write('task-tree/move'), { pane: '%81', thread: 'thread-%81', into: '%1', into_thread: 'root-thread' })

    await openActions(taskName)
    await dialog.getByRole('button', { name: /^Coordinator…/ }).waitFor()   // the task itself may be the coordinator
    await Promise.all([waitWrite('task-tree/done'), dialog.getByRole('button', { name: 'Mark done' }).click()])
    assert.deepEqual(write('task-tree/done'), { pane: '%1', thread: 'root-thread', done: true })
    await dialog.waitFor({ state: 'hidden' })
    await side().getByRole('button', { name: 'Done 1' }).click()
    await openActions(doneName)
    await Promise.all([waitWrite('task-tree/done'), dialog.getByRole('button', { name: 'Reopen' }).click()])
    assert.deepEqual(write('task-tree/done'), { pane: '%87', thread: 'thread-%87', done: false })
    await dialog.waitFor({ state: 'hidden' })
    await page.locator('[data-close-for="%1"]').click()
    const close = page.getByRole('dialog', { name: 'Close B446 Task tree?' })
    await assertCloseLayout(close, 1)
    const closeReview = close.getByRole('checkbox', { name: /B446 review/ })
    await closeReview.press('Space')
    await assertFocus(closeReview)
    assert.equal(await closeReview.isChecked(), true)
    await Promise.all([waitWrite('task-tree/close'), close.getByRole('button', { name: 'Close', exact: true }).last().click()])
    await close.getByRole('alert').getByText('The helpers changed. Review the list again.').waitFor()
    await close.getByRole('checkbox', { name: /B446 second advisor/ }).waitFor()
    assert.equal(await closeReview.isChecked(), false)
    await assertFocus(close.getByRole('button', { name: 'Cancel' }))
    assert.deepEqual(write('task-tree/close'), { pane: '%1', thread: 'root-thread', plan: closeDigest, close_idle: ['%82', '%83', '%84', '%85'], close_also: ['%86'] })
    await Promise.all([waitWrite('task-tree/close'), close.getByRole('button', { name: 'Close', exact: true }).last().click()])
    assert.deepEqual(write('task-tree/close'), { pane: '%1', thread: 'root-thread', plan: closeDigest, close_idle: ['%82', '%83', '%85'], close_also: [] })
    listing.sessions.find(pane => pane.id === '%84').state = 'Idle'
    assert.equal(writes.filter(item => item.endpoint === 'session').length, 0, 'A parent close never takes the legacy DELETE route')
    await close.waitFor({ state: 'hidden' })

    await page.locator('.app-rail').getByRole('button', { name: 'Settings', exact: true }).click()
    await page.getByRole('searchbox', { name: 'Search settings' }).fill(settingsLabel)
    const toggle = page.getByRole('switch', { name: new RegExp(settingsLabel) })
    assert.equal(await toggle.isChecked(), false)
    await Promise.all([waitWrite('prefs'), toggle.click()])
    await page.waitForFunction(() => document.querySelector('dialog.preferences input[role=switch]')?.checked)
    assert.deepEqual(write('prefs'), { changes: { task_auto_close: true } })

    await page.getByRole('button', { name: 'Close settings' }).click()
    const bugsPill = page.locator('.stack-pill[data-group-drop="bugs"]')
    if (await bugsPill.getAttribute('aria-expanded') !== 'true') await bugsPill.click()
    await page.getByRole('tab', { name: /B401 Sidebar fix, Task, idle/ }).click()
    await tasks().getByRole('tab', { name: /B401 Sidebar fix, Task, idle/ }).waitFor()
    assert.equal(await tasks().getByRole('tab').count(), 1, 'A single-task stack has a task row')

    delete worker.ask
    delete worker.answer_digest
    worker.state = 'Working'
    await open('%1', 320)
    assert.equal(await tasks().count(), 0)
    assert.equal(await panel.locator('.task-phone-stack').textContent(), 'Task tree')
    assert(await chips().evaluate(node => node.scrollLeft > 0), 'Initial phone view scrolls to a waiting helper')
    // The helper tabs replace the tab strip on a phone. The + stays in view beside them, however many there are.
    const phoneAdd = panel.getByRole('button', { name: 'New tab', exact: true })
    const addBox = await phoneAdd.boundingBox(), chipsBox = await chips().boundingBox()
    assert(addBox.width >= 44 && addBox.x + addBox.width <= 320 && addBox.x >= chipsBox.x + chipsBox.width, 'The + is in view and covers no tab')
    await phoneAdd.click()
    const newTab = page.getByRole('dialog', { name: 'New tab' })
    await newTab.waitFor()
    await page.keyboard.press('Escape')
    await newTab.waitFor({ state: 'hidden' })
    await page.getByRole('button', { name: /^Open sessions/ }).click()
    const drawer = page.getByRole('dialog', { name: 'Sessions' })
    await assertHelperLayout(drawer)
    await drawer.getByRole('button', { name: `Fold helpers of ${taskName}` }).click()
    await drawer.locator('button[data-select-pane="%1"]').focus()
    await page.keyboard.press('Tab')
    const mobileTooltip = drawer.getByRole('tooltip')
    await mobileTooltip.waitFor()
    assert.match(await mobileTooltip.innerText(), /B446 server, Worker, working/)
    assert.equal(await mobileTooltip.evaluate(node => getComputedStyle(node).transitionDuration), '0s')
    await page.keyboard.press('Escape')
    assert.equal(await mobileTooltip.isVisible(), false)
    await drawer.getByRole('button', { name: `Show helpers of ${taskName}` }).click()
    await drawer.getByRole('button', { name: `Close ${taskName}`, exact: true }).click()
    await assertCloseLayout(close, 2)
    await close.getByRole('button', { name: 'Cancel' }).click()
    await close.waitFor({ state: 'hidden' })
    await page.getByRole('button', { name: /^Open sessions/ }).click()
    await drawer.getByRole('button', { name: /B446 review, Review, needs you/ }).waitFor()
    await drawer.getByRole('button', { name: /B446 review, Review, needs you/ }).click()
    await waitChoice('%86')
    assert.equal(await panel.locator('h1').innerText(), taskName)

    // Phone, task with helpers: the stack row is hidden, so the session sheet's stack heading owns the stack actions.
    assert.equal(await panel.getByRole('button', { name: /^Stack: / }).isVisible(), false)
    await page.getByRole('button', { name: /^Open sessions/ }).click()
    await drawer.getByRole('button', { name: /^Stack Task tree, / }).focus()
    await page.keyboard.press('Tab')
    await page.keyboard.press('Tab')
    const stackActions = drawer.getByRole('button', { name: 'Actions for stack Task tree', exact: true })
    await assertFocus(stackActions)
    const stackBox = await stackActions.boundingBox()
    assert(stackBox.width >= 24 && stackBox.height >= 24, 'The stack actions button has a 24 × 24 px target')
    await page.keyboard.press('Enter')
    const stackMenu = page.getByRole('dialog', { name: 'Task tree' })
    const closeAll = stackMenu.getByRole('button', { name: 'Close all tabs…' })
    await closeAll.waitFor()
    await closeAll.focus()
    await page.keyboard.press('Enter')
    await stackMenu.locator('#group-close-title').waitFor()
    assert.match(await stackMenu.locator('#group-close-title').innerText(), /^Close all \d+ tabs in Task tree\?/)
    await stackMenu.getByRole('button', { name: 'Cancel' }).click()
    await page.keyboard.press('Escape')
    await stackMenu.waitFor({ state: 'hidden' })
    assert.equal(writes.some(item => item.endpoint === 'groups/close'), false, 'Cancel closes nothing')

    // B474 touch: ••• shows on the open row and on stack headings. Another row opens its menu by a long press.
    const phone = await browser.newContext({ viewport: { width: 320, height: 800 }, hasTouch: true, serviceWorkers: 'block', reducedMotion: 'reduce' })
    try {
      const touchPage = await phone.newPage()
      await loadFixture(touchPage)
      await touchPage.goto(`${origin}/chat/?session=%2586`)
      assert(await touchPage.evaluate(() => matchMedia('(hover: none)').matches), 'Touch emulation turns hover off')
      const touchDrawer = touchPage.getByRole('dialog', { name: 'Sessions' })
      await touchPage.getByRole('button', { name: /^Open sessions/ }).tap()
      const touch = await phone.newCDPSession(touchPage)
      await touchPage.evaluate(() => document.activeElement?.blur())
      const touchActions = name => touchDrawer.locator(`button[aria-label="Actions for ${name}"]`)
      await touchActions(reviewName).waitFor({ state: 'visible' })
      assert.equal(await touchActions(separateName).isVisible(), false, 'Touch: another row hides its •••')
      assert(await touchDrawer.getByRole('button', { name: 'Actions for stack Task tree', exact: true }).isVisible(), 'Touch: the stack heading keeps its •••')
      assert(await touchDrawer.locator('button[aria-label="Actions for stack Tether bugs"]').isVisible(), 'Touch: a stack that is not open keeps its •••')
      const scratchActions = touchDrawer.locator('.session-list > li[data-id="$2"] .session-row > .task-row-actions')
      assert(await scratchActions.count() === 1 && !await scratchActions.isVisible(), 'Touch: a closed single-tab session hides its •••')
      await touchActions(separateName).locator('xpath=..').locator('.task-row-main').focus()
      await touchPage.keyboard.press('Tab')
      await assertFocus(touchActions(separateName))
      await touchPage.evaluate(() => document.activeElement?.blur())
      const heldRow = touchActions(separateName).locator('xpath=..').locator('.task-row-main')
      await heldRow.scrollIntoViewIfNeeded()
      const held = await heldRow.boundingBox()
      const point = { x: held.x + held.width / 3, y: held.y + held.height / 2 }
      await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [point] })
      await touchPage.locator('.touch-ghost').waitFor()
      await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
      const heldMenu = touchPage.locator('dialog[open].sheet').last()
      await heldMenu.getByRole('button', { name: 'Move into task…' }).waitFor()
      await touchPage.keyboard.press('Escape')
      await heldMenu.waitFor({ state: 'hidden' })
      await touch.detach()

      const sessions = structuredClone(listing.sessions)
      await runTouchTail(touchPage, 1000)
      listing.sessions = sessions
      await runTouchTail(touchPage, 1280)
      await touchPage.close()
    } finally {
      await phone.close()
    }

    assert.deepEqual(errors, [])
    console.log('Task tree: root tabs, roving focus, dots and folds, child answers, move menu and drag, Done, close plan, no-Undo opt-in, setting, 320 px navigation and phone stack actions pass')
  } catch (error) {
    if (errors.length) console.error(errors)
    if (process.env.DEBUG_TASK_TREE) console.error((await page.locator('.crash-details pre, body').last().textContent()).slice(0, 2500))
    throw error
  } finally {
    await browser.close()
  }
}

if (require.main === module) main().catch(error => { console.error(error); process.exitCode = 1 })
module.exports = { fixture, plan, settingsLabel }
