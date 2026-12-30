// Captain at 320 and 1280 px, with the sample jobs of the approved prototype. Run: node ui/tools/verify.cjs --recipe ui/captain_surfaces.cjs --surface captain,captain-all,captain-job
const P = 'aaaaaaaaaaaa', at = Math.floor(Date.now() / 1000)
const step = (who, text, ago) => ({ who, text, at: at - ago * 60 })
const base = { project: P, ref: '', question: null, flow: 'fix', steps: ['build', 'test', 'check', 'ship', 'merge'], report: '', repo: '/srv/garden', folder: '/srv/job', live: [], proof: {}, result: '', branch: 'captain/1', files: [], pr: null, front: 0, rounds: 0, changing: '' }
const ready = (id, title, number) => ({ ...base, id, title, step: 'merge', state: 'you', helper: 'GitHub', created: at - 16 * 60, proof: { tests: true, checked: true },
  pr: { number, url: `https://example.com/pull/${number}`, checks: [6, 6] }, files: [['install.py', 2, 1], ['server/test_install.py', 8, 0]],
  question: { id: `q${id}`, kind: 'merge', text: `Merge pull request ${number}?`, options: [{ label: 'Merge', detail: '' }, { label: 'Not yet', detail: '' }] },
  events: [step('Builder', 'found the cause and fixed it', 8), step('Tests', 'passed: full server suite', 7), step('Checker', 'found nothing to fix', 1), step('You', 'opened pull request ' + number, 0), step('GitHub', 'all 6 checks passed', 0)] })
const state = {
  on: true, limit: 2, missing: null, flows: [['fix', 'Fix a ticket', 'Change, test and check. Then it asks you.'], ['plan', 'Plan first', 'A plan for your OK first, then the change.'],
    ['cause', 'Find the cause', 'A report on the cause. Nothing changes.'], ['review', 'Review a pull request', 'A list of problems. Nothing goes to GitHub.']].map(([id, name, about]) => ({ id, name, about })),
  projects: { [P]: { name: 'Garden', on: true, off: [], repos: [{ name: 'garden', path: '/srv/garden', test: 'python3 scripts/run_tests.py server', base: '', draft: false, ticket: false }] } },
  jobs: [
    ready(1, 'B1975 Update job gets hand-added settings', 20),
    { ...base, id: 2, title: 'Pin and Settings too small on touch laptops', step: 'build', state: 'working', helper: 'Builder', created: at - 240, changing: 'ui/src/ProjectMenu.css', files: [['ui/src/ProjectMenu.css', 3, 1]],
      events: [step('Builder', 'found the cause: the buttons are 30 px', 2)], live: [step('', 'Reading the button sizes in base.css', 1), step('', 'Changing ui/src/ProjectMenu.css', 0)] },
    { ...base, id: 3, title: 'Page folder keeps every old file', step: 'build', state: 'working', helper: 'Builder', created: at - 60, live: [step('', 'Reading scripts/deploy-ui.py', 0)], events: [] }],
}
const PLAN = { ...state.jobs[0], step: 'plan', flow: 'plan', steps: ['plan', 'build', 'test', 'check', 'ship', 'merge'], helper: 'Builder', proof: {}, files: [], pr: null, title: 'Export fails on long names', events: [step('Builder', 'wrote the plan', 2)],
  report: '**Cause:** `names.py:41` writes the full name, and the file system stops at 255 bytes.\n\n1. Cut the name at 120 characters.\n2. Keep the file ending.\n3. Add a test with a long name.\n\n**Risk:** two long names can become equal, so a short number goes at the end.',
  question: { id: 'q1', kind: 'plan', text: 'Cut long names before the file is written', options: [{ label: 'Build it', detail: 'Or type what to change in the plan.' }] } }
const NAMES = 'Upload test fails now and then|A screen can stay empty after an update|Show the review limit in the chat|Search misses words with accents|Copy button hides behind the keyboard|Old reminders ring twice|Long file names push the menu away|Dark mode: links are hard to read|Tab icon goes missing after a rename'.split('|')
const MANY = [...state.jobs, ready(4, NAMES[1], 21), ...Array.from({ length: 50 }, (_, index) => ({ ...base, id: 10 + index, title: NAMES[index % NAMES.length], step: 'build', helper: 'Builder', folder: '', created: at - index * 60, events: [],
  ...(index < 20 ? { state: 'working', step: ['build', 'test', 'check'][index % 3], folder: '/srv/job' } : index < 23 ? { state: 'paused', folder: '/srv/job' } : { state: 'queued' }) }))]
const DETAIL = { files: [{ name: 'ui/src/ProjectMenu.css', plus: 2, minus: 1, more: 0, lines: [['@', ''], [' ', '.menu-pin, .menu-settings {'], ['-', '  min-height: 30px;'], ['+', '  min-height: 44px;'], ['+', '  min-width: 44px;'], [' ', '}']] }],
  log: [step('', 'Reading ui/src/ProjectMenu.tsx', 3), step('', 'Changing ui/src/ProjectMenu.css', 0)] }
const REPLY = 'Two helpers are working. Two things need you, so I list them first.\n\n```captain\n# Needs you\njob 1\n# Working now | 2 of 2\njob 2\njob 3\ntab %992\nall\n```\n\nTwo small tasks can start now:\n\n```captain\nbacklog B865 Upload test fails now and then\nbacklog B672 Show the review limit in the chat\n```'
/** The helpers from `jobs`, a Captain tab beside the fixture's own tab, and one ordinary tab. Writes land in `bodies`. */
const captainOf = (jobs = state.jobs, bodies = []) => async page => {
  const live = { ...state, jobs }
  await page.route('**/mobile/api/captain?job=*', route => route.fulfill({ json: DETAIL }))
  await page.route('**/mobile/api/captain', route => { if (route.request().method() === 'POST') bodies.push(route.request().postDataJSON()); return route.fulfill({ json: live }) })
}
/** Adds a Captain tab and one ordinary tab beside the fixture's own tab. */
const arrange = async page => {
  const get = path => page.evaluate(path => fetch('/mobile/api/' + path).then(answer => answer.json()), path)
  const data = await get('sessions'), own = data.sessions[0], chat = await get(`chat?session=${encodeURIComponent(own.id)}`)
  const twin = { ...own, thread: 'captain-thread', state: 'Idle', ask: null, needs: null, attention: null, task: undefined, approval: null }
  const said = (id, role, text) => ({ id, role, text, time: new Date((at - 60) * 1000).toISOString() })
  await page.route('**/mobile/api/sessions*', route => route.fulfill({ json: { ...data, sessions: [...data.sessions, { ...twin, id: '%991', pane_name: 'Captain', tmux_pane_name: 'Captain', captain: P },
    { ...twin, id: '%992', thread: 'other', pane_name: 'Release notes', tmux_pane_name: 'Release notes', state: 'Working' }] } }))
  // The test server knows only the fixture's own tab, so its answers stand in for the two added ones.
  for (const name of ['footer', 'catalog', 'subagents']) {
    const answer = await get(`${name}?session=${encodeURIComponent(own.id)}`)
    await page.route(new RegExp(`/mobile/api/${name}\\?.*session=%2599[12]`), route => route.fulfill({ json: answer }))
  }
  await page.route('**/mobile/api/side-shells*', route => route.fulfill({ json: { shells: [] } }))
  await page.route('**/mobile/api/projects/marks', route => route.fulfill({ json: { [own.tmux_session]: { project: P, revision: 1, context: false, stale: [] } } }))
  await page.route(/\/mobile\/api\/chat\?.*session=%2599[12]/, route => route.fulfill({ json: { ...chat, session: '%991', thread: 'captain-thread', agent: 'claude', state: 'Idle', approval: null, attention: null, queued: [], messages: [said('m1', 'user', 'What’s running?'), said('m2', 'assistant', REPLY)] } }))
  await page.reload()
}
const prepare = captainOf()
const row = (page, ctx, name) => page.locator(ctx.phone ? 'dialog.drawer .captain-tabs' : '.captain-tabs').getByRole('button', { name }).filter({ visible: true }).first()
const fits = async (page, where) => {
  const wide = await page.locator(where).first().evaluate(node => node.scrollWidth - node.clientWidth)
  if (wide > 0) throw new Error(`${where} overflows by ${wide} px`)
}
const openRow = async (page, ctx, name) => {
  await arrange(page)
  if (ctx.phone) await page.getByRole('button', { name: /^(Open sessions(?:\.|$)|(?:Sessions|Menu|Open menu|Home)$)/ }).first().click()
  await row(page, ctx, name).click()
}
const open = async (page, ctx) => { await openRow(page, ctx, /^Captain/); await page.locator('.cap-dock').waitFor(); await page.locator('.assistant-message .cap-jb').first().waitFor(); await fits(page, '.chat-panel') }
const openJob = async (page, ctx, name) => { await open(page, ctx); await page.locator('.assistant-message .cap-jb', { hasText: name }).first().click(); await page.locator('.cap-panel').waitFor(); await fits(page, '.cap-panel') }
const tapped = async (page, bodies, want) => { for (let tries = 0; tries < (want.length ? 40 : 3) && !(want.length && bodies.length); tries++) await page.waitForTimeout(100); if (JSON.stringify(bodies) !== JSON.stringify(want)) throw new Error('Wrong requests: ' + JSON.stringify(bodies)) }
// The Ink dark theme: runs after the page's own start script, which sets light.
const dark = async page => {
  await prepare(page)
  await page.addInitScript(() => {
    const key = 'tmux-chat.prefs.v1'
    localStorage.setItem(key, JSON.stringify({ ...JSON.parse(localStorage.getItem(key) || '{}'), theme: 'dark', scheme: 'ink' }))
  })
}
// Two projects: the fixture's own session, and "Garden" with one tab that waits for an approval.
const OTHER = 'bbbbbbbbbbbb'
const twoProjects = async (page, more = {}) => {
  // Every device shares the projects' switches, so an earlier surface can have left one off.
  const reset = await page.evaluate(() => fetch('/mobile/api/prefs', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Codex-Mobile': '1' },
    body: JSON.stringify({ changes: { projectsOff: [], projectAlerts: {}, projectIcons: {}, projectParents: {}, pinned: [] }, stamps: Object.fromEntries(['projectsOff', 'projectParents', 'projectAlerts', 'projectIcons', 'pinned'].map(key => [key, [Date.now(), 'verify']])) }) }).then(answer => answer.ok))
  if (!reset) throw new Error('The project switches could not be reset')
  const data = await page.evaluate(() => fetch('/mobile/api/sessions').then(answer => answer.json()))
  const own = data.sessions[0]
  const twin = { ...own, id: '%990', tmux_session: '$990', label: 'Garden:0', pane_name: 'Release notes', tmux_pane_name: 'Release notes', state: 'Approval', thread: 'other-thread', ask: null, task: undefined }
  const mark = project => ({ project, revision: 1, context: false, stale: [] })
  await page.route('**/mobile/api/sessions*', route => route.fulfill({ json: { ...data, sessions: [...data.sessions, { ...twin, ...more }] } }))
  await page.route('**/mobile/api/side-shells*', route => route.fulfill({ json: { shells: [] } }))
  const levels = ['Ask first', 'Careful', 'Standard', 'Independent', 'Autopilot', 'Full auto'].map((name, level) => ({ level, name, summary: `Sample text for level ${level}.` }))
  await page.route('**/mobile/api/autonomy?project=*', route => route.fulfill({ json: { levels, global: 4, level: 4, source: 'global', project: { override: false, level: 4 }, reviewers: {}, tiers: [], models: { claude: [], codex: [] }, efforts: [] } }))
  await page.route('**/mobile/api/projects/marks', route => route.fulfill({ json: { [own.tmux_session]: mark(P), $990: mark(OTHER) } }))
  await page.reload()
}
const openSwitch = async (page, ctx, more) => {
  await twoProjects(page, more)
  if (ctx.phone) await page.getByRole('button', { name: /^(Open sessions(?:\.|$)|(?:Sessions|Menu|Open menu)$)/ }).first().click()
  const button = page.getByRole('button', { name: /^Project: / }).filter({ visible: true }).first()
  await button.waitFor()
  return button
}
const pickRow = async page => {
  await page.locator('.project-menu[open] .pm-list').waitFor() // the menu loads on its first use
  const fold = page.locator('.project-menu[open] .pm-more[aria-expanded=false]') // the sample's own project can be quiet
  if (await fold.count()) await fold.click()
  await page.locator('.project-menu[open] .pm-row:not([data-project=""])', { hasNotText: 'Garden' }).first().locator('.pm-go').click()
}
const pickOwn = async (page, ctx, more) => {
  await (await openSwitch(page, ctx, more)).click()
  await pickRow(page)
  await page.locator('.project-elsewhere').filter({ visible: true }).first().waitFor()
}
module.exports = {
  'project-list': { about: 'The project list, with what waits in each', landmark: '.project-menu[open] >> text=Garden >> nth=0',
    open: async (page, ctx) => { await (await openSwitch(page, ctx)).click() } },
  'project-settings': { about: 'The settings of one project: hide with a way back, alerts, icon, and a jump to the waiting tab', landmark: '.project-menu[open] .pm-body >> text=Needs you >> nth=0', prepare,
    open: async (page, ctx) => {
      await (await openSwitch(page, ctx)).click()
      const menu = page.locator('.project-menu[open]'), row = menu.locator('.pm-row', { hasText: 'Garden' })
      if (!ctx.phone) {
        await row.hover()
        if (await row.locator('.pm-actions').evaluate(node => getComputedStyle(node).opacity) !== '1') throw new Error('The buttons do not show under the pointer')
        await row.getByRole('button', { name: 'Pin Garden' }).click()
        await menu.getByRole('button', { name: 'Unpin Garden' }).waitFor()
        const fold = menu.locator('.pm-more[aria-expanded=false]')
        if (await fold.count()) await fold.click()
        const own = await menu.locator('.pm-row:not([data-project=""])', { hasNotText: 'Garden' }).first().locator('.pm-name').textContent()
        await menu.locator('.pm-search input').fill(own); await menu.locator('.pm-search input').press('Enter')
        await menu.waitFor({ state: 'detached' })
        const now = page.getByRole('button', { name: `Project: ${own}` }).filter({ visible: true }).first()
        await now.click()
      }
      if (await menu.locator('.pm-detail').count()) {
        const title = menu.locator('.pm-detail h3'), other = menu.locator('.pm-row:not([data-project=""])', { hasNotText: 'Garden' }).first(), own = await other.locator('.pm-name').textContent()
        const shows = async (name, why) => { await page.waitForTimeout(250); if (await title.textContent() !== name) throw new Error(`${why}: the details show ${await title.textContent()}`) }
        const touch = await page.evaluate(() => matchMedia('(any-pointer: coarse)').matches)
        if (touch) { for (const node of await menu.locator('.pm-actions').all()) if (await node.evaluate(item => getComputedStyle(item).opacity) !== '1') throw new Error('A button that takes taps is invisible') }
        await other.hover(); await shows(own, 'A pointer that rests on a row')
        const from = await row.locator('.pm-name').boundingBox(), to = await menu.locator('.pm-detail').boundingBox()
        await page.mouse.move(from.x + 5, from.y + 5); await page.mouse.move(to.x + 60, to.y + 60)
        await shows(own, 'A pointer that crosses Garden on its way')
        await menu.locator('.pm-search input').fill('gard'); await shows('Garden', 'A search'); await menu.locator('.pm-search input').fill('')
        await row.getByRole('button', { name: 'Settings for Garden' }).click()
        await menu.locator('.pm-body').getByRole('button', { name: 'Rename' }).first().click(); await menu.getByLabel('New name').fill('Half typed')
        await other.hover(); await shows('Garden', 'An open rename form')
        await menu.locator('.pm-search input').fill(own); await menu.locator('.pm-search input').press('ArrowDown'); await shows('Garden', 'A search with an open rename form'); await menu.locator('.pm-search input').fill('')
        if (await menu.getByLabel('New name').inputValue() !== 'Half typed') throw new Error('The typed name is lost')
        await menu.locator('.pm-body').getByRole('button', { name: 'Rename' }).first().click()
      }
      await row.getByRole('button', { name: 'Settings for Garden' }).click()
      const body = menu.locator('.pm-body')
      await body.getByRole('switch', { name: /^Show in the list/ }).click()
      if (!ctx.phone) await menu.getByRole('button', { name: 'Show 1 hidden' }).waitFor()
      await body.getByRole('switch', { name: /^Show in the list/ }).click()
      await body.getByRole('button', { name: /^Alerts/ }).click()
      await page.getByRole('option', { name: 'Urgent only' }).click()
      await body.getByRole('button', { name: 'Icon' }).click()
      await body.getByRole('button', { name: 'rocket', exact: true }).click()
      await page.waitForFunction(() => fetch('/mobile/api/prefs').then(answer => answer.json()).then(({ prefs }) => prefs.projectAlerts?.bbbbbbbbbbbb === 'urgent' && prefs.projectIcons?.bbbbbbbbbbbb === 'rocket'))
      await body.getByRole('button', { name: 'Icon' }).click()
      await body.getByRole('button', { name: 'Release notes' }).waitFor()
      await body.evaluate(node => node.scrollTo(0, 0)); await body.evaluate(node => node.parentElement.scrollTo(0, 0))
    } },
  'project-home': { about: 'Home with the project switcher', landmark: '.project-switch >> visible=true',
    open: async page => {
      await page.route('**/mobile/api/attention', route => route.fulfill({ json: { handled_today: 0 } }))
      await twoProjects(page)
      await page.getByRole('button', { name: /^Home/ }).filter({ visible: true }).first().click()
    } },
  'project-one': { about: 'One project: the other project leaves the tabs and Catch up, and its count stays', landmark: '.project-elsewhere >> visible=true',
    open: async (page, ctx) => {
      const button = await openSwitch(page, ctx)
      const nav = page.locator('nav.session-groups').filter({ visible: true }).first()
      await page.getByRole('button', { name: 'Sessions', exact: true }).filter({ visible: true }).first().click()
      if (!(await nav.textContent()).includes('Garden')) throw new Error('All projects does not show both')
      await button.click()
      await pickRow(page)
      await page.getByText('1 elsewhere').filter({ visible: true }).first().waitFor()
      if ((await nav.textContent()).includes('Garden')) throw new Error('The other project is still in the list')
      await page.getByRole('button', { name: /^Catch up/ }).filter({ visible: true }).first().click()
      if ((await nav.textContent()).includes('Release notes')) throw new Error('The other project is still in Catch up')
    } },
  'project-last': { about: 'The other project is off: the chosen one keeps its switch, and a Captain question there still counts', landmark: '.project-elsewhere >> visible=true',
    prepare: page => page.route('**/mobile/api/captain', route => route.fulfill({ json: { ...state, projects: { ...state.projects, [OTHER]: { ...state.projects[P], name: 'Garden' } }, jobs: [{ ...state.jobs[0], project: OTHER }] } })),
    open: async (page, ctx) => {
      await pickOwn(page, ctx)
      await page.getByRole('button', { name: 'Settings', exact: true }).filter({ visible: true }).first().click()
      const settings = page.locator('dialog.preferences[open]')
      await settings.locator('input[type=search]').first().fill('projects')
      await settings.getByText('Garden', { exact: true }).first().click()
      await page.keyboard.press('Escape')
      if (await settings.count()) await page.keyboard.press('Escape')
      if (ctx.phone && !await page.locator('.project-switch').filter({ visible: true }).count()) await page.getByRole('button', { name: /^(Open sessions(?:\.|$)|(?:Sessions|Menu|Open menu)$)/ }).first().click()
      await page.getByText('2 elsewhere').filter({ visible: true }).first().waitFor() // the approval and the Captain question
      await page.getByRole('button', { name: /^Project: / }).filter({ visible: true }).first().click()
      if ((await page.locator('.project-menu[open] .pm-list').textContent()).includes('Garden')) throw new Error('The project is still on')
      await page.keyboard.press('Escape')
    } },
  'project-urgent': { about: 'An urgent question of another project opens the deck with its card', landmark: '.action-deck[open] >> text=Delete the old release?',
    open: async (page, ctx) => {
      const more = {}
      await pickOwn(page, ctx, more)
      more.ask = { pane: '%990', thread: 'other-thread', since: at - 60, next: 'Delete the old release?', kind: 'question', urgent: true, opened: false, snoozed_until: null }
    } },
  'captain-keep': { about: 'A question that arrives later waits behind the card on the screen', landmark: '.cap-ask >> text=Merge pull request 20?',
    prepare: page => { page.capJobs = [ready(4, 'A screen can stay empty after an update', 21), ...state.jobs.slice(1)]; return captainOf(page.capJobs)(page) },
    open: async (page, ctx) => {
      await open(page, ctx)
      const card = page.locator('.cap-ask')
      await card.getByText('Merge pull request 21?').waitFor()
      page.capJobs.unshift(state.jobs[0])
      await card.getByRole('button', { name: /^2 of 2/ }).waitFor()
      await card.getByText('Merge pull request 21?').waitFor()
      await card.getByRole('button', { name: /^2 of 2/ }).click()
    } },
  'captain-dark': { about: 'The Captain chat in the Ink dark theme', prepare: dark, open, landmark: 'html[data-theme=dark] .cap-ask' },
  captain: { about: 'The Captain tab: a normal chat with live rows and the first thing that needs you', prepare, open, landmark: '.cap-ask >> text=Merge pull request 20?' },
  'captain-merge': { about: 'Merge sends one answer that names the question', landmark: '.app-toast >> text=Merged pull request 20', prepare: page => captainOf(state.jobs, page.capBodies = [])(page),
    open: async (page, ctx) => {
      await open(page, ctx); await page.waitForTimeout(700)
      await page.locator('.cap-ask').getByRole('button', { name: 'Merge', exact: true }).click()
      await tapped(page, page.capBodies, [{ action: 'answer', job: 1, question: 'q1', text: 'Merge' }])
    } },
  'captain-all': { about: 'All helpers: 54 of them, with counts, a search and folded groups', landmark: '.cap-all .cap-hr >> nth=0', prepare: page => captainOf(MANY, page.capBodies = [])(page),
    open: async (page, ctx) => {
      await openRow(page, ctx, /^All helpers/)
      const all = page.locator('.cap-all')
      await all.getByRole('button', { name: 'Show 16 more' }).waitFor()
      await all.getByRole('button', { name: /^27\s*Queue/ }).click()
      if (await all.locator('.cap-hr').count() !== 27) throw new Error('The queue does not show all its helpers')
      await all.getByRole('button', { name: /^27\s*Queue/ }).click()
      await all.getByLabel('Find a helper').fill('accents')
      if (!await all.locator('.cap-hr').count() || (await all.locator('.cap-hr').allTextContents()).some(text => !text.includes('accents'))) throw new Error('The search shows other helpers')
      await all.getByLabel('Find a helper').fill('')
      await all.getByRole('button', { name: /^Pause Pin and Settings/ }).click()
      await tapped(page, page.capBodies, [{ action: 'pause', job: 2 }])
      await fits(page, '.cap-log')
      await page.locator('.cap-log').evaluate(node => node.scrollTo(0, 0))
    } },
  'captain-job': { about: 'One working helper: its steps, what it does now, and Pause', prepare, landmark: '.cap-panel >> text=Pause stops it at once',
    open: async (page, ctx) => { await openJob(page, ctx, 'Pin and Settings'); await page.mouse.move(0, 0) } },
  'captain-diff': { about: 'What the helper changed', prepare, landmark: '.cap-panel .cap-df .a >> nth=0',
    open: async (page, ctx) => { await openJob(page, ctx, 'Pin and Settings'); await page.locator('.cap-panel').getByRole('button', { name: 'Changes 1' }).click(); await page.locator('.cap-df .a').first().waitFor(); await fits(page, '.cap-panel') } },
  'captain-more': { about: 'The menu of a helper, and a message to it', landmark: '.cap-pm >> text=Stop for good', prepare: page => captainOf(state.jobs, page.capBodies = [])(page),
    open: async (page, ctx) => {
      await openJob(page, ctx, 'Pin and Settings')
      const panel = page.locator('.cap-panel')
      await panel.getByLabel('Tell this helper something').fill('Keep the old class name'); await panel.getByRole('button', { name: 'Send', exact: true }).click()
      await tapped(page, page.capBodies, [{ action: 'tell', job: 2, text: 'Keep the old class name' }])
      await panel.getByRole('button', { name: 'More for this helper' }).click()
    } },
  'captain-stop': { about: 'Stop for good asks first', landmark: '.cap-sure >> text=You can’t undo this.', prepare: page => captainOf(state.jobs, page.capBodies = [])(page),
    open: async (page, ctx) => {
      await openJob(page, ctx, 'B1975')
      await page.getByRole('button', { name: 'More for this helper' }).click(); await page.getByRole('menuitem', { name: /^Stop for good/ }).click()
      await page.locator('.cap-sure').getByText('Pull request 20 stays on GitHub.').waitFor()
      await tapped(page, page.capBodies, [])
    } },
  'captain-ready': { about: 'A helper whose change is ready', prepare, landmark: '.cap-panel >> text=Merge pull request 20', open: (page, ctx) => openJob(page, ctx, 'B1975') },
  'captain-turn': { about: 'Pause that turns into Merge under the finger takes no tap at first, and one a moment later', landmark: '.app-toast >> text=Merged pull request 20',
    prepare: page => { page.capJobs = [{ ...state.jobs[0], state: 'github', question: null }, ...state.jobs.slice(1)]; return captainOf(page.capJobs, page.capBodies = [])(page) },
    open: async (page, ctx) => {
      await openJob(page, ctx, 'B1975')
      const button = page.locator('.cap-panel .cap-ctl .big')
      await button.getByText('Pause', { exact: true }).waitFor()
      page.capJobs[0] = state.jobs[0]
      // The click comes from the page itself, in the moment of the change: a slow test machine cannot miss it.
      await page.evaluate(() => new Promise(done => {
        const look = () => { const now = document.querySelector('.cap-panel .cap-ctl .big'); if (!/Merge pull request/.test(now?.textContent ?? '')) return void requestAnimationFrame(look); now.click(); done() }
        look()
      }))
      await page.waitForTimeout(700)
      await tapped(page, page.capBodies, [])
      await button.click()
      await tapped(page, page.capBodies, [{ action: 'answer', job: 1, question: 'q1', text: 'Merge' }])
    } },
  'captain-paused': { about: 'A paused helper: Continue is the one filled button', landmark: '.cap-panel .cap-bt.go2', prepare: captainOf([{ ...state.jobs[1], state: 'paused', live: [] }, ...state.jobs.slice(2)]),
    open: async (page, ctx) => { await open(page, ctx); await page.locator('.assistant-message .cap-jb', { hasText: 'Pin and Settings' }).click(); await page.locator('.cap-panel').waitFor() } },
  'captain-plan': { about: 'A plan that waits for approval', landmark: '.cap-panel .cap-report >> text=names.py >> nth=0', prepare: captainOf([PLAN, ...state.jobs.slice(1)]), open: (page, ctx) => openJob(page, ctx, 'Export fails') },
  'project-group': { about: 'A project becomes part of another: one row, its tabs count there, and it can separate again', landmark: '.project-menu[open] .pm-body >> text=Part of this project',
    open: async (page, ctx) => {
      await (await openSwitch(page, ctx)).click()
      const menu = page.locator('.project-menu[open]')
      const row = menu.locator('.pm-row', { hasText: 'Garden' })
      const join = async () => {
        await menu.getByRole('button', { name: 'Settings for Garden' }).click()
        await menu.getByRole('button', { name: /^Part of/ }).click()
        await page.getByRole('option').nth(1).click()
      }
      await join()
      await menu.getByRole('button', { name: 'Separate Garden' }).waitFor()
      await menu.locator('.pm-body').getByRole('button', { name: 'Release notes' }).waitFor() // its waiting tab counts in the parent
      if (!ctx.phone && await row.count()) throw new Error('The part still has its own row')
      await menu.getByRole('button', { name: 'Separate Garden' }).click()
      if (ctx.phone) await menu.getByRole('button', { name: 'Back to projects' }).click()
      await row.first().waitFor()
      await join()
      await menu.getByRole('button', { name: 'Separate Garden' }).scrollIntoViewIfNeeded()
    } },
  'captain-tab': { about: 'A helper opens as a tab: the request names the job, and a refusal shows', landmark: '.cap-pd >> text=A helper changed agent settings', prepare, expect: { delegate: 409 },
    open: async (page, ctx) => {
      const bodies = []
      await page.route('**/mobile/api/delegate', route => { bodies.push(route.request().postDataJSON()); return route.fulfill({ status: 409, json: { error: 'A helper changed agent settings in this job.' } }) })
      await openJob(page, ctx, 'Pin and Settings')
      await page.getByRole('button', { name: 'More for this helper' }).click(); await page.getByRole('menuitem', { name: /^Open as a tab/ }).click()
      await page.locator('.cap-panel').getByText('A helper changed agent settings').waitFor()
      if (bodies.length !== 1 || bodies[0].captain_job !== 2 || 'message' in bodies[0] || 'cwd' in bodies[0]) throw new Error('Wrong request: ' + JSON.stringify(bodies))
    } },
  'project-captain': { about: 'Captain in the settings of one project: two repositories and the workflows', landmark: '.project-menu[open] .pm-parts >> text=Workflows',
    prepare: page => page.route('**/mobile/api/captain', route => route.fulfill({ json: { ...state, projects: { ...state.projects, [OTHER]: { ...state.projects[P], name: 'Garden', off: ['review'],
      repos: [{ name: 'garden-api', path: '/srv/garden-api', test: 'npm run test', base: 'dev', draft: true, ticket: true }, { name: 'garden-jobs', path: '/srv/garden-jobs', test: 'pytest', base: '', draft: false, ticket: false }] } } } })),
    open: async (page, ctx) => {
      await (await openSwitch(page, ctx)).click()
      const menu = page.locator('.project-menu[open]'), bodies = []
      page.on('request', request => { if (request.method() === 'POST' && request.url().endsWith('/mobile/api/captain')) bodies.push(request.postDataJSON()) })
      await menu.getByRole('button', { name: 'Settings for Garden' }).click()
      await menu.getByRole('button', { name: /repositories and workflows/ }).click()
      await menu.getByRole('button', { name: /^garden-api/ }).click()
      await menu.getByLabel('Pull requests go into').fill('main')
      await menu.getByRole('button', { name: 'Save', exact: true }).click()
      await menu.getByLabel('Pull requests go into').waitFor({ state: 'detached' })
      await menu.getByRole('switch', { name: /^Review a pull request/ }).click()
      await page.waitForTimeout(300)
      const [saved, flow] = bodies
      if (saved?.base !== 'main' || saved.repo !== '/srv/garden-api' || !saved.draft || !saved.ticket || flow?.flow !== 'review' || flow.on !== true) throw new Error('Wrong request: ' + JSON.stringify(bodies))
      await menu.getByRole('button', { name: /^garden-api/ }).click()
      await menu.locator('.pm-parts').evaluate(node => node.scrollIntoView({ block: 'start' }))
    } },
  'captain-list': { about: 'Captain and All helpers beside the tabs; the Captain tab itself is not repeated below them', prepare, landmark: '.captain-tabs >> visible=true',
    open: async (page, ctx) => {
      await arrange(page)
      if (ctx.phone) await page.getByRole('button', { name: /^(Open sessions(?:\.|$)|(?:Sessions|Menu|Open menu|Home)$)/ }).first().click()
      await row(page, ctx, /^All helpers/).waitFor()
      const nav = page.locator('nav.session-groups').filter({ visible: true }).first()
      await page.getByRole('button', { name: 'Sessions', exact: true }).filter({ visible: true }).last().click()
      await nav.getByText('Release notes').first().waitFor()
      if (await nav.getByText('Captain', { exact: true }).count()) throw new Error('The Captain tab shows twice')
    } },
  'captain-send': { about: 'Send to Captain in the + menu of a normal tab', prepare, expect: { message: 409 }, landmark: '.attach-menu >> text=Send to Captain',
    ready: async page => { // Two sends: a refusal keeps the text, a success clears it.
      const box = page.locator('.composer textarea').first(), item = page.getByRole('menuitem', { name: 'Send to Captain', exact: true })
      if (await box.inputValue() !== 'Fix the slow export') throw new Error('The task is not in the box')
      await item.waitFor()
    },
    open: async page => {
      await arrange(page)
      const box = page.locator('.composer textarea').first(), plus = page.getByRole('button', { name: 'Add photos and files' }).first()
      const item = page.getByRole('menuitem', { name: 'Send to Captain', exact: true }), bodies = []
      let refuse = true
      // The run at the other width left its text as a saved draft. Wait for it, or it loads while this run types.
      const saved = await page.evaluate(() => fetch('/mobile/api/prefs').then(answer => answer.json()).then(data => Object.keys(data.prefs.drafts ?? {}).length))
      if (saved) await page.waitForFunction(() => document.querySelector('.composer textarea')?.value)
      await page.route('**/mobile/api/message', route => {
        bodies.push(route.request().postDataJSON())
        return refuse ? route.fulfill({ status: 409, json: { error: 'Captain waits for an answer first. Nothing was sent.' } }) : route.fulfill({ json: { ok: true, delivery: 'submitted' } })
      })
      const send = async () => { await box.fill('Fix the slow export'); await plus.click(); await item.click() }
      await send()
      await page.getByText('Nothing was sent.').first().waitFor()
      if (await box.inputValue() !== 'Fix the slow export') throw new Error('A refused task left the box')
      refuse = false
      await send()
      await page.getByText('Sent to Captain.').first().waitFor()
      if (await box.inputValue()) throw new Error('A sent task stayed in the box')
      if (bodies.length !== 2 || bodies.some(body => body.session !== '%991' || !body.message.startsWith('Fix the slow export\n\n(Sent from the tab “'))) throw new Error('Wrong request: ' + JSON.stringify(bodies))
      await box.fill('Fix the slow export'); await plus.click()
    } },
  'captain-settings': { about: 'The switches in Settings', prepare, landmark: 'dialog.preferences[open] >> text=/^garden$/',
    open: async (page, ctx) => {
      if (ctx.phone) await page.getByRole('button', { name: /^(Open sessions(?:\.|$)|(?:Sessions|Menu|Open menu|Home)$)/ }).first().click()
      await page.getByRole('button', { name: 'Settings', exact: true }).first().click()
      await page.locator('dialog.preferences[open] input[type=search]').first().fill('captain')
    } },
}
