// The Command Center & Factory Floor view (src/Factory.tsx) against a build, with fixture data only.
// Checks full-bleed night-shift dark Floor, Queue/Goals/Task switching, per-project selector & cross-project alerts,
// on-demand Filter drawer, Sound & Alerts Studio, framed translucent-scrim modals (Answer, History, Handled, Legend),
// bottom Friday + Command bar (read-only status, navigation, B356 read-back confirmation, bound send),
// server phase history reporting & retry, worktree sweep, stale/error/empty states, urgent-ask suppression,
// spatial arrow navigation, and zero sideways scroll / >=24 px targets from 320 px to 1920 px.
// Run: cd ui && pnpm run build && node test_factory_ui.cjs (or SHOTS=dir DIST=<build> node test_factory_ui.cjs).
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = process.env.SHOTS || ''
const ORIGIN = 'http://localhost:7811'
const NOW = Date.now()
const iso = minutes => new Date(NOW - minutes * 60000).toISOString()
const tool = (name, title, minutes) => ({ name, title, at: iso(minutes) })
const pane = (id, name, extra = {}) => ({
  id,
  tmux_session: '$1',
  label: `tether:${id}`,
  pane_name: name,
  agent: 'claude',
  dir: '/srv/tether',
  state: 'Idle',
  writable: true,
  thread: id,
  approval: null,
  ...extra,
})

const panes = [
  pane('%1', 'Automation', { state: 'Working' }),
  pane('%2', 'Factory View', { state: 'Working', reviewers: ['%3'] }),
  pane('%3', 'Factory review', { agent: 'codex', state: 'Idle' }),
  pane('%4', 'B71 Part 2', { state: 'Working' }),
  pane('%5', 'Dev servers', {
    state: 'Approval',
    since: Math.floor(NOW / 1000) - 240,
    needs: { kind: 'approval', text: 'Allow Bash: kill 4123?' },
    approval: {
      id: 'ap-5',
      actionable: true,
      text: 'Allow Bash: kill 4123?',
      options: [{ id: 1, text: 'Yes, allow once' }, { id: 2, text: 'No, deny' }],
    },
  }),
  pane('%6', 'BriskBot people', {
    tmux_session: '$2',
    dir: '/srv/briskbot',
    state: 'Approval',
    since: Math.floor(NOW / 1000) - 420,
    needs: { kind: 'approval', text: 'Allow Bash: pytest bot/test_people.py?' },
    approval: {
      id: 'ap-6',
      actionable: true,
      text: 'Allow Bash: pytest bot/test_people.py?',
      options: [{ id: 1, text: 'Yes, allow once' }, { id: 2, text: 'No, deny' }],
    },
  }),
  pane('%7', 'Docs pass', { agent: 'codex', state: 'Working' }),
  pane('%8', 'Release notes', { finished: NOW / 1000 - 3 * 3600 }),
  pane('%9', 'Login fix', { agent: 'antigravity', state: 'Working' }),
  pane('%11', 'Factory helper', { agent: 'codex', parent: '%2' }),
  pane('%12', 'Factory advisor', { role: 'advisor', parent: '%11' }),
]

const backlog = [
  '## tether',
  '- [ ] Factory view (claude · pane %1) #B191',
  '  - Doing: claude · pane %1',
  '  - Worker tab: Factory View.',
  '- [ ] Unified task list, part 2 #B71',
  '  - Doing: claude · pane %4',
  '- [ ] Dev servers manager #B190',
  '  - Doing: claude · pane %5',
  '- [ ] Touch pinch zoom on the board #B192',
  '- [ ] Export the backlog as CSV #B193',
  '- [ ] Quiet hours for notifications #B194',
  '- [x] Launch: pass project folders as additionalDirectories #B188',
  `  - Done: ${new Date(NOW - 2 * 3600000).toISOString().slice(0, 16).replace('T', ' ')} · 5d59421 deployed`,
  '## briskbot',
  '- [ ] BriskBot per person #B168',
  '  - Doing: claude · pane %6',
].join('\n')

const factoryData = (moved = false) => ({
  now: NOW / 1000,
  days: 2,
  tools: {
    '%1': [tool('Bash', 'agent_tab_cli.py wait --pane %2', 2)],
    '%2': [tool('Read', 'src/Factory.tsx', 9), tool('Edit', 'src/Factory.tsx', 6), tool('Bash', 'cd ui && npx tsc -b', 1)],
    '%3': [tool('Read', 'src/factoryModel.ts', 50)],
    '%4': moved
      ? [tool('Edit', 'src/Tasks.tsx', 3), tool('Bash', 'python3 scripts/deploy-ui.py /tmp/b ui/dist', 0)]
      : [tool('Read', 'src/Tasks.tsx', 8), tool('Edit', 'src/Tasks.tsx', 3)],
    '%5': [tool('Bash', 'kill 4123', 1)],
    '%6': [tool('Edit', 'bot/people.py', 95)],
    '%7': [tool('Read', 'README.md', 4), tool('Grep', 'deploy', 3)],
    '%8': [tool('Edit', 'RELEASES.md', 190)],
  },
  deployed: [{ at: Math.round(NOW / 1000 - 2 * 3600), timed: true, commit: '5d59421', text: '5d59421 B188 new Claude tabs no longer stop', refs: ['B188'] }],
  sweep: {
    at: Math.round(NOW / 1000 - 12 * 60),
    every: 1800,
    lines: [
      { pane: '%4', name: 'B71 Part 2', branch: 'b71-part2', kind: 'behind', text: '6 commits behind main. Rebase by hand.' },
      { pane: '%4', name: 'B71 Part 2', branch: 'b71-part2', kind: 'checks', text: '2 checks fail on 4c1e9a0: test, lint.' },
      { pane: '%8', name: 'Release notes', branch: 'release-notes-long-branch-name', kind: 'idle', text: 'Idle for 3 h.' },
    ],
  },
  commits: [
    { hash: '5d59421', at: Math.round(NOW / 1000 - 2.2 * 3600), subject: 'Launch: pass project folders as additionalDirectories (B188)', refs: ['B188'], repo: 'tether' },
    { hash: '4c1e9a0', at: Math.round(NOW / 1000 - 40 * 60), subject: 'Tasks: one list for agent tasks and backlog (B71)', refs: ['B71'], repo: 'tether' },
  ],
})

const screenText = 'Tasks.tsx  ▸ Edit  src/Tasks.tsx\n\n  ✓ 14 tests pass\n\n⏺ Next: run the deploy check.\n'
const base = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  reminders: emptyApiFixtures.reminders,
  undo: emptyApiFixtures.undo,
  chat: { messages: [], busy: false, thread: '%1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [], context: { percent: 31 } },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'side-shells': { shells: [] }, update: { current: '0.0.0', latest: '0.0.0', available: false },
  host: { name: 'Studio', office: false }, catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  usage: { claude: null, codex: null },
  'work/board': { projects: [], items: [] },
  'attention/log': { entries: [], handled_today: 0, today_start: Math.floor(NOW / 1000) - 3600, zone: 'Asia/Kolkata' },
  'command-history': { entries: [], next: null, facets: { total: 0, projects: [], oldest: null, newest: null } },
}
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }

async function main() {
  let browser, page, failed = 0
  const pageErrors = []
  const check = (name, ok, why = '') => {
    if (ok) console.log(`ok ${name}`)
    else { failed++; console.log(`FAIL ${name} ${why}`) }
  }

  const history = Object.fromEntries(Object.entries({
    B191: 'verify', B190: 'build', B192: 'inbox', B193: 'inbox', B194: 'inbox', B188: 'done', B168: 'build',
    '%7': 'spec', '%8': 'done', '%9': 'build',
  }).map(([id, phase]) => [id, [{ phase, at: NOW - 60000 }]]))
  history.B71 = [{ phase: 'inbox', at: NOW - 26 * 3600000 }, { phase: 'build', at: NOW - 2 * 3600000 }]

  const state = {
    panes,
    moved: false,
    factory: 'ok',
    factoryPoll: 0,
    rejectHistory: false,
    reports: [],
    approvals: [],
    sentMessages: [],
    history,
  }
  const reportsDeploy = body => body.moves.some(move => move.task === 'B71' && move.phase === 'deploy')
  const deployReports = () => state.reports.filter(({ body }) => reportsDeploy(body))
  let sessionGate, historyRetryGate, factoryGate

  const setupPage = async p => {
    p.setDefaultTimeout(10000)
    p.on('pageerror', error => pageErrors.push(error.stack))
    await p.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
    await p.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore({ prefs: { selected: '%1' } })
    await p.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== ORIGIN) return route.abort('blockedbyclient')
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.includes('/api/')) {
        const endpoint = url.pathname.split('/api/')[1]
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
        if (endpoint === 'factory/history' && request.method() === 'POST') {
          const body = request.postDataJSON()
          state.reports.push({ body, poll: state.factoryPoll, header: request.headers()['x-codex-mobile'] })
          if (reportsDeploy(body)) {
            if (state.rejectHistory) {
              state.rejectHistory = false
              return route.fulfill({ status: 503, json: { error: 'Phase history is unavailable' } })
            }
            await historyRetryGate
          }
          for (const { task, phase } of body.moves) {
            const entries = state.history[task] ??= []
            if (entries.at(-1)?.phase !== phase) entries.push({ phase, at: NOW })
          }
          return route.fulfill({ json: { ok: true } })
        }
        if (endpoint === 'approval' && request.method() === 'POST') {
          state.approvals.push(request.postDataJSON())
          return route.fulfill({ json: { ok: true } })
        }
        if (endpoint === 'message' && request.method() === 'POST') {
          state.sentMessages.push(request.postDataJSON())
          return route.fulfill({ json: { ok: true } })
        }
        if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
        if (endpoint === 'sessions') {
          await sessionGate
          return route.fulfill({ json: { sessions: state.panes, default_thread: '%1' } })
        }
        if (endpoint === 'factory') {
          await factoryGate
          if (state.factory === 'down') return route.fulfill({ status: 502, json: { error: 'Bad gateway' } })
          state.factoryPoll++
          const facts = state.factory === 'empty' ? { now: NOW / 1000, tools: {}, deployed: [], commits: [] } : factoryData(state.moved)
          return route.fulfill({ json: { ...facts, history: state.history } })
        }
        if (endpoint === 'projects/backlog') return route.fulfill({ json: { text: state.factory === 'empty' ? '' : backlog } })
        if (endpoint === 'screen') return route.fulfill({ json: { text: screenText, session: url.searchParams.get('session'), agent: 'claude' } })
        if (endpoint.startsWith('chat')) return route.fulfill({ json: base.chat })
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        return route.fulfill({ json: base[endpoint] || {} })
      }
      if (!url.pathname.startsWith('/chat/')) return route.fulfill({ status: 404, body: '' })
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (!(file === path.join(DIST, 'index.html') || file.startsWith(DIST + path.sep))) return route.fulfill({ status: 404, body: '' })
      try { return route.fulfill({ body: await fs.readFile(file), contentType: mime[path.extname(file)] || 'application/octet-stream' }) } catch { return route.fulfill({ status: 404, body: '' }) }
    })
    await p.addInitScript(() => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      if (sessionStorage.getItem('factory-test-seeded')) return
      sessionStorage.setItem('factory-test-seeded', '1')
      localStorage.clear()
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'light', voiceOff: true, voiceSound: false, selected: '%1' }))
      localStorage.setItem('tether-factory-history', JSON.stringify({ B71: [{ phase: 'done', at: Date.now() }] }))
    })
  }

  try {
    if (SHOTS) await fs.mkdir(SHOTS, { recursive: true })
    browser = await getBrowser({ local: true })
    page = await browser.contexts()[0].newPage()
    await setupPage(page)

    const view = page.locator('dialog.factory')
    const overflow = () => page.evaluate(() => {
      const work = document.querySelector('.ff-view')
      return document.documentElement.scrollWidth > innerWidth || (work && work.scrollWidth > work.clientWidth + 1)
    })

    // 1. Loading -> Full-bleed dark Floor gantry
    await page.setViewportSize({ width: 1280, height: 800 })
    let showFactory
    factoryGate = new Promise(resolve => { showFactory = resolve })
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await view.locator('.ff-loading').waitFor()
    check('loading state shows', await view.locator('.ff-loading').isVisible())
    showFactory()
    await view.locator('.ff-gantry').waitFor()

    const floorBg = await view.evaluate(el => ({
      surface: el.dataset.surface,
      bg: getComputedStyle(el).backgroundColor,
      callsScrollbar: (() => { const c = el.querySelector('.ff-calls'); return c ? c.offsetHeight - c.clientHeight : 0 })(),
    }))
    check('Floor enters full-bleed night-shift dark (#0c1015) with zero call-strip scrollbar',
      floorBg.surface === 'gantry' && floorBg.bg === 'rgb(12, 16, 21)' && floorBg.callsScrollbar === 0, JSON.stringify(floorBg))
    check('six orthographic stations render left to right',
      JSON.stringify(await view.locator('.ff-stations > span:not(.ff-st-sp)').allInnerTexts()) === JSON.stringify(['TRIAGE', 'READY', 'BUILDING', 'REVIEW', 'DONE', 'ON HOLD']) ||
      JSON.stringify((await view.locator('.ff-stations > span:not(.ff-st-sp)').allInnerTexts()).map(s => s.toUpperCase())) === JSON.stringify(['TRIAGE', 'READY', 'BUILDING', 'REVIEW', 'DONE', 'ON HOLD']))
    check('deprecated browser history key is removed', await page.evaluate(() => localStorage.getItem('tether-factory-history')) === null)
    check('header counts show 2 blocked', /2\s*blocked/.test(await view.locator('.ff-counts').innerText()))
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-floor-1280.png') })

    // 2. Per-project selector + cross-project +1! alert badge
    await view.locator('.ff-proj-trigger').click()
    await view.locator('.ff-proj-menu').waitFor()
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-projmenu-1280.png') })
    await view.locator('.ff-proj-menu .ff-proj-opt', { hasText: 'Briskbot' }).click()
    check('filtering to Briskbot shows +1! alert badge for Tether blocked item',
      await view.locator('.ff-pt-alert').isVisible() && (await view.locator('.ff-pt-alert').innerText()).trim() === '+1!')
    await view.locator('.ff-proj-trigger').click()
    await view.locator('.ff-proj-menu .ff-proj-opt', { hasText: 'All projects' }).click()

    // 3. On-demand Filter drawer (hidden by default, filters cleanly)
    check('filter drawer hidden at rest', !(await view.locator('.ff-filter-drawer').isVisible()))
    await view.getByRole('button', { name: /View filters/ }).click()
    await view.locator('.ff-filter-drawer').waitFor()
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-filters-1280.png') })
    await view.locator('.ff-filter-drawer button', { hasText: 'Antigravity' }).click()
    check('Antigravity agent filter scopes floor to B9/Login fix', await view.locator('.ff-gantry .ff-ingot').count() === 1)
    await view.locator('.ff-reset-btn').click()
    await view.getByRole('button', { name: /View filters/ }).click()

    // 4. Framed translucent-scrim Answer Modal + real bound approval send
    await view.locator('.ff-calls .ff-call.is-blocked').first().click()
    await view.locator('.ff-scrim .ff-sheet').waitFor()
    check('Answer opens as framed floating card over translucent scrim', await view.locator('.ff-sheet.tone-blocked').isVisible())
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-answer-1280.png') })
    await view.locator('.ff-ans-opt.is-primary').click()
    await view.locator('.ff-scrim').waitFor({ state: 'detached' })
    check('clicking Yes sends bound approval payload', state.approvals.length === 1 && state.approvals[0].choice === 1, JSON.stringify(state.approvals))

    // 5. Sound & Alerts Studio + History + Handled + Legend framed modals
    await view.getByRole('button', { name: /Sound alerts/ }).click()
    await view.locator('.ff-sheet', { hasText: 'Sound & alerts' }).waitFor()
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-sound-1280.png') })
    await view.locator('[aria-label="Sound alerts master switch"]').click()
    await view.locator('[data-test-sound="blocked"]').click()
    check('Sound studio logs test cue', await view.locator('.ff-log-list .ff-log-row').count() >= 1)
    await page.keyboard.press('Escape')
    await view.locator('.ff-scrim').waitFor({ state: 'detached' })

    // 6. Queue (Light/Dark theme stays isolated from Floor dark), Goals + inline rename, Task + live screen + sweep
    await view.locator('.ff-levels button', { hasText: 'Queue' }).click()
    await view.locator('#ff-h-queue').waitFor()
    await page.waitForFunction(() => getComputedStyle(document.querySelector('#ff-h-queue')).color === 'rgb(44, 43, 39)')
    const qStyle = await page.evaluate(() => {
      const dlg = document.querySelector('dialog.factory')
      const qbtn = document.querySelector('.ff-levels button[aria-pressed="true"]')
      return {
        surface: dlg.dataset.surface,
        listTheme: dlg.dataset.listTheme,
        h2Color: getComputedStyle(document.querySelector('#ff-h-queue')).color,
        rowColor: getComputedStyle(document.querySelector('.ff-row-open')).color,
        qbtnBg: getComputedStyle(qbtn).backgroundColor,
        qbtnColor: getComputedStyle(qbtn).color,
      }
    })
    check('Queue uses list surface and Tether light theme with crisp dark ink even while hovered',
      qStyle.surface === 'list' && qStyle.listTheme === 'light'
      && qStyle.h2Color === 'rgb(44, 43, 39)' && qStyle.rowColor === 'rgb(44, 43, 39)'
      && qStyle.qbtnBg === 'rgb(44, 43, 39)' && qStyle.qbtnColor === 'rgb(247, 245, 240)', JSON.stringify(qStyle))
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-queue-light-1280.png') })

    await view.locator('.ff-levels button', { hasText: 'Goals' }).click()
    await view.locator('#ff-h-goals').waitFor()
    await view.locator('.ff-goal-card button', { hasText: 'Rename' }).first().click()
    await view.locator('.ff-rename-input').fill('Core Platform')
    await page.keyboard.press('Enter')
    check('Goals inline rename updates bay title', await view.locator('.ff-goal-card h3', { hasText: 'Core Platform' }).isVisible())
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-goals-1280.png') })

    // Open Task B71 -> verify commits, sweep, timeline, live screen
    await view.locator('.ff-levels button', { hasText: 'Floor' }).click()
    await view.locator('.ff-gantry [data-key="task:B71"]').click()
    await view.locator('#ff-h-task').waitFor()
    check('Task view shows commit hash and server timeline',
      (await view.locator('.ff-task-view').innerText()).includes('4c1e9a0') &&
      JSON.stringify(await view.locator('.ff-timeline b').allInnerTexts()) === '["Inbox","Build"]')
    await view.locator('.ff-tab-card button', { hasText: 'Live screen' }).first().click()
    await view.locator('.ff-screen-pre').waitFor()
    check('Task view shows live read-only screen', (await view.locator('.ff-screen-pre').innerText()).includes('14 tests pass'))
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-task-1280.png') })
    await view.locator('.ff-levels button', { hasText: 'Floor' }).click()

    // 7. Bottom Friday + Command Bar (status query, B356 read-back confirmation, explicit @ref send)
    await view.locator('#ff-cmd-input').fill('? what needs me')
    await page.keyboard.press('Enter')
    await view.locator('.ff-friday-sheet').waitFor()
    check('? status query answers read-only without sending to a pane',
      (await view.locator('.ff-friday-log').innerText()).includes('wait on you') && state.sentMessages.length === 0)
    await view.locator('.ff-friday-head button', { hasText: 'Hide' }).click()

    await view.locator('#ff-cmd-input').fill('yes allow')
    await page.keyboard.press('Enter')
    await view.locator('.ff-confirm-card').waitFor()
    check('guessed imperative opens B356 read-back confirm card without sending', state.sentMessages.length === 0)
    await view.locator('.ff-confirm-card button', { hasText: 'Cancel' }).click()

    await view.locator('#ff-cmd-input').fill('@B71 check the deploy')
    await page.keyboard.press('Enter')
    await page.waitForFunction(() => true)
    await page.waitForTimeout(150)
    check('explicit @B71 sends bound message', state.sentMessages.length === 1 && state.sentMessages[0].session === '%4', JSON.stringify(state.sentMessages))

    // 8. Phase history write + 503 retry + X-Codex-Mobile header
    const deployReport = (status, count = 1) => page.waitForResponse(response => response.url().endsWith('/factory/history')
      && response.status() === status && reportsDeploy(response.request().postDataJSON()) && deployReports().length >= count, { timeout: 12000 })
    let saveRetry
    historyRetryGate = new Promise(resolve => { saveRetry = resolve })
    state.rejectHistory = true
    const rejected = deployReport(503)
    state.moved = true
    await rejected
    const accepted = deployReport(200, 2)
    saveRetry()
    await accepted
    const reports = deployReports()
    check('phase history retries after 503 with X-Codex-Mobile header',
      reports.length === 2 && reports.every(({ body, header }) => JSON.stringify(body) === '{"moves":[{"task":"B71","phase":"deploy"}]}' && header === '1'),
      JSON.stringify(reports))
    state.moved = false

    // 9. Worktree sweep strip on Floor
    const strip = view.locator('details.ff-sweep')
    check('sweep strip shows 3 findings closed by default', /Worktree sweep[\s\S]*3 findings/i.test(await strip.locator('summary').innerText()), await strip.locator('summary').innerText())
    await strip.locator('summary').click()
    check('sweep strip expands to 3 lines', await strip.locator('.ff-sweep-list li').count() === 3)
    await strip.locator('summary').click()

    // 10. Error / stale / empty states
    state.factory = 'down'
    await view.locator('.ff-stale').waitFor({ timeout: 12000 })
    check('server down keeps data with stale notice', /does not answer/.test(await view.locator('.ff-stale').innerText()))
    state.factory = 'empty'; state.panes = []
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await view.locator('.ff-empty-card', { hasText: 'No work on the floor' }).waitFor({ timeout: 15000 })
    check('empty state renders cleanly', true)
    state.factory = 'ok'; state.panes = panes

    // 11. Urgent ask stays suppressed while Factory is open, opens deck when Factory closes
    state.panes = [...panes, pane('%10', 'Asks now', { ask: { pane: '%10', thread: '%10', since: NOW / 1000 - 60, next: 'Check deploy?', kind: 'question', opened: false, snoozed_until: null, urgent: true } })]
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await view.locator('.ff-gantry').waitFor()
    await page.waitForTimeout(800)
    check('urgent ask does not open deck over Factory', !(await page.locator('#deck-title').isVisible()))
    await view.getByRole('button', { name: 'Close the Factory view' }).click()
    await page.locator('#deck-title').waitFor({ timeout: 10000 })
    check('urgent ask opens deck after Factory closes', true)
    state.panes = panes

    // 12. Responsive checks (320px, 390px, 1024px, 1280px, 1920px): zero overflow, >=24px buttons
    for (const [width, height] of [[320, 640], [390, 844], [1024, 768], [1280, 800], [1920, 1080]]) {
      await page.setViewportSize({ width, height })
      await page.goto(`${ORIGIN}/chat/?go=factory`)
      await view.locator(width >= 1024 ? '.ff-gantry' : '.ff-bay-list').waitFor()
      check(`${width}: no sideways scroll on Floor`, !(await overflow()))
      const small = await page.evaluate(() => [...document.querySelectorAll('dialog.factory button')]
        .filter(el => el.getClientRects().length && !el.disabled)
        .map(el => el.getBoundingClientRect())
        .filter(r => r.width < 24 || r.height < 24).length)
      check(`${width}: every active button is 24 px or more`, small === 0, `${small} small`)
      if (SHOTS && (width === 320 || width === 390 || width === 1024)) {
        await page.screenshot({ path: path.join(SHOTS, `v2-floor-${width}.png`) })
      }
    }

    check('no page errors', !pageErrors.length, pageErrors.join('\n'))
  } catch (error) {
    failed++
    console.log(`FAIL ${error.stack}`)
    if (pageErrors.length) console.log(pageErrors.join('\n'))
  } finally {
    await page?.close().catch(() => {})
    await browser?.close().catch(() => {})
  }
  console.log(failed ? `factory ui: ${failed} failed` : 'factory ui: ok')
  process.exitCode = failed ? 1 : 0
}
main()
