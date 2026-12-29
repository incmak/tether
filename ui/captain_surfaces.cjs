// Captain at 320 and 1280 px, with the sample jobs of the approved prototype. Run: node ui/tools/verify.cjs --recipe ui/captain_surfaces.cjs --surface project-list,project-home,project-one,project-last,project-urgent,captain,captain-keep,captain-dark,captain-job,captain-list,captain-send,captain-settings
const P = 'aaaaaaaaaaaa', at = Math.floor(Date.now() / 1000)
const step = (who, text, ago) => ({ who, text, at: at - ago * 60 })
const base = { project: P, ref: '', question: null, live: [], proof: {}, result: '', branch: 'captain/1', files: [] }
const state = {
  on: true, limit: 2, missing: null, steps: ['build', 'test', 'check', 'ship'], talking: [],
  projects: { [P]: { name: 'Tether', repo: '/srv/tether', test: 'python3 scripts/run_tests.py server', on: true } },
  chats: { [P]: [{ who: 'you', text: 'Fix BS-1600 and BS-1601, and check why the export is slow.', jobs: [], at: at - 1100 },
    { who: 'captain', text: 'Started all three. I’ll come back when something needs you.', jobs: [1, 2, 3], at: at - 1080 }] },
  jobs: [
    { ...base, id: 1, title: 'Export fails on long names', ref: 'BS-1600', step: 'ship', state: 'you', helper: 'Tether', created: at - 1080, proof: { tests: true, checked: true },
      files: [['server/export/names.py', 31, 6], ['server/export/test_names.py', 11, 1]],
      question: { id: 'q1', kind: 'ship', text: 'Ready to open a pull request', options: [{ label: 'Open pull request', detail: '' }, { label: 'Not yet', detail: '' }] },
      events: [step('Builder', 'found the cause: names over 120 characters, and cut them', 9), step('Tests', 'passed', 6), step('Checker', 'found nothing to fix', 1)] },
    { ...base, id: 2, title: 'Dates are filed twice', ref: 'BS-1601', step: 'build', state: 'working', helper: 'Builder', created: at - 240, events: [],
      live: [step('', 'Searching for parse_date', 1), step('', 'Reading server/filing/dates.py', 0), step('', 'Changing server/filing/dates.py', 0)] },
    { ...base, id: 3, title: 'Export is slow', step: 'build', state: 'queued', helper: 'Builder', created: at - 120, events: [] }],
}
const prepare = page => page.route('**/mobile/api/captain', route => {
  return route.fulfill({ json: state })
})
const open = async (page, ctx) => {
  const button = page.getByRole('button', { name: /^Captain/ }).first()
  if (ctx.phone) await page.getByRole('button', { name: /^(Open sessions(?:\.|$)|(?:Sessions|Menu|Open menu|Home)$)/ }).first().click()
  await button.click()
  await page.locator('.cap-ask').waitFor()
  const wide = await page.evaluate(() => { const d = document.querySelector('.captain-page'); return d.scrollWidth - d.clientWidth })
  if (wide > 0) throw new Error(`Captain overflows by ${wide} px`)
}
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
    body: JSON.stringify({ changes: { projectsOff: [], projectAlerts: {}, projectIcons: {}, pinned: [] }, stamps: Object.fromEntries(['projectsOff', 'projectAlerts', 'projectIcons', 'pinned'].map(key => [key, [Date.now(), 'verify']])) }) }).then(answer => answer.ok))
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
  'captain-keep': { about: 'A question that arrives later does not replace the card on the screen', landmark: '.captain-page[open] .cap-ask >> text=2 of 2',
    prepare: async page => {
      const later = { ...state.jobs[1], id: 2, state: 'you', live: [], question: { id: 'q2', kind: 'choice', text: 'Which date wins?', options: [{ label: 'The first', detail: '' }] } }
      let reads = 0
      await page.route('**/mobile/api/captain', route => route.fulfill({ json: { ...state, jobs: [reads++ < 3 ? { ...state.jobs[0], state: 'working', question: null } : state.jobs[0], later, state.jobs[2]] } }))
    },
    open: async (page, ctx) => {
      await open(page, ctx)
      const card = page.locator('.cap-ask')
      if (!(await card.textContent()).includes('Which date wins?')) throw new Error('The first card is not the waiting one')
      await card.getByText('2 of 2').waitFor()
      if (!(await card.textContent()).includes('Which date wins?')) throw new Error('The new question replaced the card')
    } },
  'captain-dark': { about: 'The Captain chat in the Ink dark theme', prepare: dark, open, landmark: 'html[data-theme=dark] .captain-page[open] .cap-ask' },
  captain: { about: 'The Captain chat with a question', prepare, open, landmark: '.captain-page[open] .cap-ask' },
  'captain-job': { about: 'One working job, with the live steps of its helper', prepare, landmark: '.captain-page[open] .cap-live',
    open: async (page, ctx) => { await open(page, ctx); await page.locator('.cap-job').nth(1).click() } },
  'captain-list': { about: 'The list of projects and jobs', prepare, landmark: '.captain-page[open] .cap-side .cap-row.kid >> nth=0',
    open: async (page, ctx) => { await open(page, ctx); if (ctx.phone) await page.locator('.cap-menu').click() } },
  'captain-send': { about: 'Send to Captain in the + menu of a normal tab', prepare, expect: { captain: 409 }, landmark: '.attach-menu >> text=Send to Captain',
    ready: async page => { // Two sends: a refusal keeps the text, a success clears it.
      const box = page.locator('.composer textarea').first(), item = page.getByRole('menuitem', { name: 'Send to Captain', exact: true })
      if (await box.inputValue() !== 'Fix the slow export') throw new Error('The task is not in the box')
      await item.waitFor()
    },
    open: async page => {
      const box = page.locator('.composer textarea').first(), plus = page.getByRole('button', { name: 'Add photos and files' }).first()
      const item = page.getByRole('menuitem', { name: 'Send to Captain', exact: true }), bodies = []
      let refuse = true
      // The run at the other width left its text as a saved draft. Wait for it, or it loads while this run types.
      const saved = await page.evaluate(() => fetch('/mobile/api/prefs').then(answer => answer.json()).then(data => Object.keys(data.prefs.drafts ?? {}).length))
      if (saved) await page.waitForFunction(() => document.querySelector('.composer textarea')?.value)
      await page.route('**/mobile/api/captain', route => {
        if (route.request().method() !== 'POST') return route.fallback()
        bodies.push(route.request().postDataJSON())
        return refuse ? route.fulfill({ status: 409, json: { error: 'Captain has no project for this tab’s folder. Nothing was sent.' } }) : route.fallback()
      })
      const send = async () => { await box.fill('Fix the slow export'); await plus.click(); await item.click() }
      await send()
      await page.getByText('Nothing was sent.').first().waitFor()
      if (await box.inputValue() !== 'Fix the slow export') throw new Error('A refused task left the box')
      refuse = false
      await send()
      await page.getByText('Sent to Captain.').first().waitFor()
      if (await box.inputValue()) throw new Error('A sent task stayed in the box')
      if (bodies.length !== 2 || bodies.some(body => body.action !== 'send' || body.text !== 'Fix the slow export' || !body.folder)) throw new Error('Wrong request: ' + JSON.stringify(bodies))
      await box.fill('Fix the slow export'); await plus.click()
    } },
  'captain-settings': { about: 'The switches in Settings', prepare, landmark: 'dialog.preferences[open] >> text=Tests: python3 scripts/run_tests.py server',
    open: async (page, ctx) => {
      if (ctx.phone) await page.getByRole('button', { name: /^(Open sessions(?:\.|$)|(?:Sessions|Menu|Open menu|Home)$)/ }).first().click()
      await page.getByRole('button', { name: 'Settings', exact: true }).first().click()
      await page.locator('dialog.preferences[open] input[type=search]').first().fill('captain')
    } },
}
