// Live browser checks against fixture replies. Terminal writes stay in the route mock.
const assert = require('node:assert/strict')
const { mkdir, readFile } = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const origin = 'http://127.0.0.1:9876'
const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const shots = process.env.SHOTS
const pane = { id: '%1', tmux_session: '$1', label: 'Keys test', pane_name: 'Keys test', agent: 'claude',
  writable: true, state: 'Input needed', thread: 'screen-thread', approval: null, dir: '/workspace/probe', holdEpoch: 'screen:12' }
const pinned = { ...pane, id: '%2', pane_name: 'Pinned chat', thread: 'pinned-thread', holdEpoch: 'screen:5' }
const permissions = { id: 'permissions', reason: 'permissions', text: 'Permissions',
  permissions: { tabs: ['Recently blocked', 'Allow', 'Ask', 'Deny', 'Auto mode', 'Workspace'], tab: 'Allow',
    lines: ["Claude Code won't ask before using allowed tools.", '❯ Add a new rule…'], empty: false, selected: 1,
    hint: '↓ to navigate · ←/→ to switch · / to search · Esc to close' },
  screenPrompt: 'permissions-prompt', screenKeys: ['Down', 'Left', 'Right', 'Escape'] }
const { screenPrompt, screenKeys, ...oldPermissions } = permissions
const headsUp = { text: 'Heads up · Try a command', state: 'explained', note: 'Tell me more.',
  options: [{ key: '1', label: 'Understood' }, { key: '2', label: 'Chat in main session' }, { key: '0', label: 'Dismiss' }],
  screenPrompt: 'footer-prompt', screenKeys: ['1'] }
const mime = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.woff2': 'font/woff2' }
const replies = {
  ...emptyApiFixtures,
  catalog: { commands: [], plugins: [], mcp: [], note: '' },
  host: { name: 'Fixture server', office: false },
  update: { current: '0.0.0', latest: '0.0.0', available: false },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'side-shells': { shells: [] },
  'codex-runs': { pane: pane.id, running: 0, runs: [] },
  'projects/backlog': { text: '' },
  'work/board': { projects: [], items: [], stages: [] },
  'browser/signed/access': { requests: [], grants: [], ended: [] },
  usage: { claude: null, codex: null },
}

async function main() {
  if (shots) await mkdir(shots, { recursive: true })
  const browser = await getBrowser({ local: true })
  try {
    for (const width of [320, 1280]) {
      const context = await browser.newContext({ serviceWorkers: 'block', viewport: { width, height: 800 } })
      try {
        const page = await context.newPage()
        page.setDefaultTimeout(5000)
        await page.emulateMedia({ reducedMotion: 'reduce' })
        await page.routeWebSocket('**/*', socket => socket.close())
        const errors = [], writes = []
        let active = permissions, shownHeads = null, agent = 'claude', bang = null, approval = null
        const prefs = prefsStore({ prefs: { uiUsage: false, sidePins: [{ pane: pinned.id }] } })
        page.on('pageerror', error => errors.push(error.message))
        await page.route('**/*', async route => {
          const request = route.request(), url = new URL(request.url())
          if (url.origin !== origin) return route.abort()
          if (url.pathname.startsWith('/mobile/api/')) {
            const endpoint = url.pathname.slice('/mobile/api/'.length)
            if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
            if (request.method() !== 'GET') {
              if (endpoint === 'key') writes.push(request.postDataJSON())
              return route.fulfill({ json: { ok: true } })
            }
            if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
            if (endpoint === 'sessions') return route.fulfill({ json: { sessions: [{ ...pane, agent }, pinned], default_thread: pane.thread } })
            if (endpoint === 'chat') {
              const pin = url.searchParams.get('session') === pinned.id
              const target = pin ? pinned : { ...pane, agent }
              const attention = pin ? { ...permissions, screenPrompt: 'pinned-prompt' } : active
              return route.fulfill({ json: { ...target, session: target.id, messages: [], earlier: 0, busy: !!bang, attention, ...(pin ? {} : { bang, approval }) } })
            }
            if (endpoint === 'footer') return route.fulfill({ json: { observed: true, holdEpoch: pane.holdEpoch, heads_up: shownHeads } })
            return route.fulfill({ json: replies[endpoint] ?? {} })
          }
          const asset = url.pathname === '/chat/' ? 'index.html' : url.pathname.slice('/chat/'.length)
          if (!url.pathname.startsWith('/chat/') || path.resolve(dist, asset) !== path.join(dist, asset)) return route.abort()
          try { return route.fulfill({ body: await readFile(path.join(dist, asset)), contentType: mime[path.extname(asset)] }) }
          catch { return route.fulfill({ status: 404, body: '' }) }
        })
        await page.addInitScript(() => {
          localStorage.setItem('tmux-chat.prefs.synced', '1')
          localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', voiceOff: true, uiUsage: false, sidePins: [{ pane: '%2' }] }))
        })
        const visit = () => page.goto(`${origin}/chat/?session=%251`)
        const postKey = async (control, expected) => {
          const response = page.waitForResponse(reply => reply.request().method() === 'POST' && new URL(reply.url()).pathname === '/mobile/api/key')
          await control.click()
          assert.deepEqual((await response).request().postDataJSON(), expected)
        }
        const scope = { session: pane.id, thread: pane.thread, holdEpoch: pane.holdEpoch }
        const dock = page.locator('.status-content:not([hidden]) .perm-panel')
        const up = dock.getByRole('button', { name: 'Move up' })
        const down = dock.getByRole('button', { name: 'Move down' })
        const enter = dock.getByRole('button', { name: 'Select (Enter)' })
        const tab = dock.getByRole('tab', { name: 'Workspace' })
        const menu = page.locator('.keys-menu')
        const openMenu = () => page.getByRole('button', { name: /^Session, .* and keys$/ }).click()
        const fits = async control => assert(await control.evaluate(el => {
          const box = el.getBoundingClientRect()
          return box.x >= 0 && box.right <= innerWidth && box.height >= 24
        }))

        await visit()
        await dock.waitFor()
        assert(await up.isDisabled())
        assert(await enter.isDisabled())
        assert(await down.isEnabled())
        await fits(down)
        if (shots) await page.screenshot({ path: path.join(shots, `permissions-${width}.png`) })
        await postKey(down, { ...scope, key: 'Down', screenPrompt })
        await postKey(tab, { ...scope, key: 'Right', permissionsTab: 'Workspace', screenPrompt })
        assert.equal(writes.length, 2, 'a tab switch sends one checked request')
        await openMenu()
        assert(await menu.getByRole('button', { name: /^Enter/ }).isDisabled())
        await postKey(menu.getByRole('button', { name: /^Esc/ }), { ...scope, key: 'Escape', screenPrompt, escape: 'key' })

        await page.locator('.side-pin-bubble, .pins-status-chip').click()
        const pinDock = page.locator('.side-pin-quick .perm-panel')
        await pinDock.waitFor()
        await postKey(pinDock.getByRole('tab', { name: 'Workspace' }), {
          session: pinned.id, thread: pinned.thread, holdEpoch: pinned.holdEpoch,
          key: 'Right', permissionsTab: 'Workspace', screenPrompt: 'pinned-prompt',
        })

        active = oldPermissions
        await visit()
        await dock.waitFor()
        assert(await down.isDisabled())
        assert(await tab.isDisabled())
        await down.dispatchEvent('click')
        await openMenu()
        assert(await menu.getByRole('button', { name: /^Esc/ }).isDisabled())
        assert.equal(writes.length, 4, 'unbound controls send no key')
        // B1415 r2 #3: Claude maps a card with no screen binding to [] keys; Ctrl+C still works there.
        await postKey(menu.getByRole('button', { name: /^Ctrl\+C/ }), { ...scope, key: 'C-c' })

        // Stop on a running ! command sends Ctrl+C, also under a Claude card with no binding.
        bang = { command: 'sleep 30', seconds: 3, output: '' }
        await visit()
        const stop = page.getByRole('button', { name: 'Stop this command' })
        await stop.waitFor()
        await fits(stop)
        if (shots) await page.screenshot({ path: path.join(shots, `bang-stop-${width}.png`) })
        await postKey(stop, { ...scope, key: 'C-c' })
        bang = null

        active = null
        shownHeads = headsUp
        await visit()
        const heads = page.locator('.heads-up')
        const headsButton = page.getByRole('button', { name: /Heads up/ })
        await headsButton.waitFor()
        if (await headsButton.getAttribute('aria-expanded') !== 'true') await headsButton.click()
        await heads.waitFor()
        assert(await heads.getByRole('button', { name: 'Dismiss' }).isDisabled())
        if (shots) await page.screenshot({ path: path.join(shots, `heads-up-${width}.png`) })
        await postKey(heads.getByRole('button', { name: 'Chat in main session' }), {
          ...scope, key: '1', card: true, screenPrompt: headsUp.screenPrompt,
        })
        assert.equal(await page.locator('.composer textarea').inputValue(), headsUp.note)

        shownHeads = null
        agent = 'codex'
        await visit()
        await openMenu()
        await postKey(menu.getByRole('button', { name: /^Enter/ }), { ...scope, key: 'Enter' })

        // An Antigravity approval card with no keys takes no raw key, Ctrl+C neither (the server refuses each one).
        agent = 'antigravity'
        active = null
        approval = { id: 'agy-run-1', text: 'Run this command?\n\nsleep 2', actionable: true, showWhole: true, screenKeys: [],
          options: [{ id: 1, text: 'Yes, run command', selected: true }, { id: 2, text: 'No, cancel' }],
          answers: { approve: 1, reject: 2 } }
        const before = writes.length
        await visit()
        await page.getByText('Run this command?').first().waitFor()
        await openMenu()
        assert(await menu.getByRole('button', { name: /^Ctrl\+C/ }).isDisabled())
        assert(await menu.getByRole('button', { name: /^Enter/ }).isDisabled())
        await menu.getByRole('button', { name: /^Ctrl\+C/ }).dispatchEvent('click')
        assert.equal(writes.length, before, 'no raw key reaches an agy approval card')
        approval = null
        assert.deepEqual(errors, [])
        console.log(`Screen keys at ${width}px: permissions, pinned reply, menu, mixed versions, Claude Ctrl+C and ! Stop, heads-up, Codex and agy card passed`)
      } finally {
        await context.close()
      }
    }
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
