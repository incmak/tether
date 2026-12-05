// B573: "Worked for …" on each reply that the transcript marks as a turn end (worked_ms), also when the next turn
// started without a prompt row, and inside a folded scheduled run. Every API request stays in this page's fixtures.
const fs = require('node:fs/promises'), path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')
const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
const at = minute => `2026-12-04T09:${String(minute).padStart(2, '0')}:00.000Z`
const messages = [
  { id: '1', role: 'user', text: 'Run the check', time: at(0) },
  { id: '2', role: 'assistant', text: 'Starting the check.', time: at(1) },
  { id: '3', role: 'assistant', kind: 'actions', text: 'Ran npm test', count: 1, time: at(2) },
  { id: '4', role: 'assistant', text: 'The check passed.', time: at(3), worked_ms: 924000 },
  // The next turn starts from a background task: a notice, no prompt row.
  { id: '5', role: 'assistant', kind: 'notice', title: 'Background task', text: 'Task done', time: at(4) },
  { id: '6', role: 'assistant', text: 'The background task finished cleanly.', time: at(5), worked_ms: 5000 },
  { id: '7', role: 'user', text: 'Thanks', time: at(6) },
  // A scheduled run with a short reply folds into one line.
  { id: '8', role: 'assistant', kind: 'notice', title: 'Scheduled run', text: 'nightly', quiet: 'schedule', watch: 'nightly', cron: 'c1', time: at(7) },
  { id: '9', role: 'assistant', text: 'Nightly build is green.', time: at(8), worked_ms: 61000 },
]
const fixture = {
  ...emptyApiFixtures,
  sessions: { sessions: [{ id: '%1', tmux_session: '$1', label: 'project:0.1', pane_name: 'Check', agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: 't1', approval: null, ask: null }], default_thread: 't1' },
  chat: { messages, busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  feedback: { ratings: {} },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, stream: {}, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: true, available: true, reason: '', agents: [], asks: [] }, 'browser/tabs': { tabs: [] },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
  undo: { entries: [], next_undo: null, next_redo: null, next_undo_label: null, next_redo_label: null },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
}
let failed = 0
const check = (name, ok, detail = '') => { console.log(`${ok ? 'ok' : 'FAIL'} ${name}${ok ? '' : ' ' + detail}`); if (!ok) failed++ }
;(async () => {
  const browser = await getBrowser(); const context = await browser.newContext({ viewport: { width: 390, height: 844 } }); const page = await context.newPage()
  try {
    await page.routeWebSocket('**/*', s => s.close())
    const prefs = prefsStore()
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.startsWith('/mobile/api/')) {
        const ep = url.pathname.slice(12)
        if (ep === 'prefs') return route.fulfill({ json: route.request().method() === 'GET' ? prefs.get() : prefs.post(route.request().postDataJSON()) })
        if (route.request().method() === 'POST') return route.fulfill({ json: {} })
        if (ep === 'stream') return route.fulfill({ status: 204, body: '' })
        if (ep.startsWith('chat')) return route.fulfill({ json: fixture.chat })
        return route.fulfill({ json: fixture[ep] || {} })
      }
      if (url.pathname.startsWith('/chat/')) {
        const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.join(DIST, decodeURIComponent(url.pathname.slice(5)))
        try { return await route.fulfill({ body: await fs.readFile(file), contentType: MIME[path.extname(file)] || 'application/octet-stream' }) } catch { return route.fulfill({ status: 404, body: '' }) }
      }
      return route.abort()
    })
    await page.addInitScript(() => {
      localStorage.clear(); localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'system', voiceOff: true, voiceSound: false }))
    })
    await page.goto('http://localhost:9/chat/?session=%251')
    const reply = id => page.locator(`.chat-page [data-msg-id="${id}"]`)
    await reply('6').locator('.message-actions').waitFor()

    const label = id => reply(id).locator('.message-actions .message-time').textContent()
    check('the first turn end shows its duration', (await label('4')).startsWith('Worked for 15m 24s · '), await label('4'))
    check('a turn started by a notice shows its own duration', (await label('6')).startsWith('Worked for 5s · '), await label('6'))
    check('a reply inside a turn has no action row', await reply('2').locator('.message-actions').count() === 0)
    check('the label has a machine-readable time', await reply('4').locator('.message-time time[datetime]').count() === 1)
    check('the separator is hidden from screen readers', await reply('4').locator('.message-time [aria-hidden="true"]').textContent() === ' · ')

    const fold = page.locator('.chat-page details.watch-row').first()
    await fold.locator('summary').click()
    const folded = fold.locator('.watch-reply[data-msg-id="9"] .message-time')
    await folded.waitFor()
    check('a reply in a folded scheduled run shows its duration', (await folded.textContent()).startsWith('Worked for 1m 01s · '), await folded.textContent())
  } catch (error) {
    console.log('FAIL ' + (error?.stack || error)); failed++
  } finally {
    await context.close()
  }
  console.log(failed ? `${failed} failed` : 'worked label: all checks pass')
  process.exit(failed ? 1 : 0)
})()
