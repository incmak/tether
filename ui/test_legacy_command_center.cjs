// Run from ui/: node test_legacy_command_center.cjs [SHOTS_DIR]. The legacy chat (/mobile/chat/, server/index.html +
// server/app.js) on Codex's agent command center (B832, review 20). Tether sends no keys there: the panel names the
// screen, shows the server's message and offers only Open terminal, with no raw keys and no typing. Attention values
// come from the server's live_status on its own captures.
const { strict: assert } = require('node:assert')
const fs = require('node:fs/promises')
const path = require('node:path')
const { execFileSync } = require('node:child_process')
const { getBrowser } = require('./browser_test_helper.cjs')

const server = path.resolve(__dirname, '../server')
const shots = process.argv[2] || ''
const origin = 'http://127.0.0.1:9877'
const pane = { id: '%21', tmux_session: '$1', label: 'Legacy', dir: '/fixture', agent: 'codex', state: 'Idle',
  writable: true, thread: 'legacy-thread', approval: null }
// The attention values come from the server's live_status on its own captures (test_codex_command_center's helper).
const SCREENS = JSON.parse(execFileSync('python3', ['-c', `
import contextlib, io, json, os, sys
sys.path.insert(0, sys.argv[1])
os.chdir(sys.argv[1])
import test_codex_command_center as t
out = {}
with contextlib.redirect_stderr(io.StringIO()):  # the reader logs each refusal
    for name, version, capture in (('all_120', '0.172.0', 'all_120'), ('thread_locked_120', '0.172.0', 'thread_locked_120'),
                                   ('unread_locked_44', '0.173.0', 'thread_locked_44'), ('unread_narrow_60', '0.172.0', 'narrow_60')):
        out[name] = t.LockLayoutTests().status(t.frame(capture), dict(t.ENTRY, agent_version=version))['attention']
print(json.dumps(out))
`, server], { encoding: 'utf8', maxBuffer: 1 << 24 }))
const cases = [
  { name: 'all_120', heading: 'Agent command center', note: 'Use the terminal to pick a task.' },
  { name: 'thread_locked_120', heading: 'Conversation open elsewhere',
    note: 'This conversation is open in another app. Use the terminal to continue.' },
  { name: 'unread_locked_44', heading: 'Codex is blocked here', note: 'Tether cannot read this screen in Codex 0.173.0. '
    + 'Tether was checked against Codex 0.172.0. Use the terminal to continue.' },
  { name: 'unread_narrow_60', heading: 'Agent command center',
    note: 'Tether cannot read this command center in Codex 0.172.0. Use the terminal to pick a task.' },
]
for (const { name } of cases) {
  if (SCREENS[name]?.reason !== 'command-center') throw new Error(`The server does not read ${name} as a command center`)
}
const attentionFor = name => SCREENS[name]

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    const page = await browser.contexts()[0].newPage()
    page.setDefaultTimeout(4000)
    const errors = [], writes = []
    let current
    page.on('pageerror', error => errors.push(error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (request.method() !== 'GET') {
          writes.push({ endpoint, body: request.postDataJSON() })
          return route.fulfill({ json: { accepted: true } })
        }
        const attention = current.attention ?? attentionFor(current.name)
        if (endpoint === 'sessions') return route.fulfill({ json: { sessions: [{ ...pane, attention }], default_thread: pane.thread } })
        // Working: a background task can run while the command center shows. Stop sends Escape, so it must stay hidden.
        if (endpoint === 'chat') return route.fulfill({ json: { ...pane, session: pane.id, messages: [], busy: true, state: 'Working', earlier: 0, attention } })
        return route.fulfill({ json: {} })
      }
      if (url.pathname === '/mobile/chat/') return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(server, 'index.html')) })
      if (url.pathname === '/mobile/app.js') return route.fulfill({ contentType: 'text/javascript', body: await fs.readFile(path.join(server, 'app.js')) })
      if (url.pathname.startsWith('/mobile/vendor/')) {
        return route.fulfill({ contentType: 'text/javascript', body: await fs.readFile(path.join(server, 'vendor', path.basename(url.pathname))) })
      }
      return route.fulfill({ status: 204, body: '' })
    })

    const panel = page.locator('#attention')
    for (const width of [320, 1280]) {
      await page.setViewportSize({ width, height: 800 })
      for (current of cases) {
        writes.length = 0
        await page.goto(`${origin}/mobile/chat/?session=%2521`)
        await panel.waitFor()
        await page.waitForFunction(heading => document.querySelector('#attention > strong')?.textContent === heading, current.heading)
        const where = `${current.name} at ${width} px`
        assert.equal(await panel.getAttribute('aria-label'), current.heading, where)
        assert.equal(await page.locator('#attention-note').textContent(), current.note, where)
        assert.equal(await page.locator('#attention-note').isVisible(), true, where)
        assert.equal(await page.locator('#attention-keys button:visible').count(), 0, `${where}: no raw keys`)
        assert.equal(await page.locator('#attention-type').isVisible(), false, `${where}: no typing`)
        assert.equal(await page.locator('#attention-card').isVisible(), false, `${where}: no card`)
        assert.equal(await page.locator('#working').isVisible(), false, `${where}: no Stop`)
        if (shots) await panel.screenshot({ path: path.join(shots, `legacy-${current.name}-${width}.png`) })
        await page.getByRole('button', { name: 'Open terminal', exact: true }).click()
        await page.waitForFunction(() => document.querySelector('#model-frame')?.getAttribute('src')?.includes('/terminal/live/'))
        assert.equal(new URL(await page.locator('#model-frame').getAttribute('src'), origin).searchParams.get('arg'), 'z' + pane.id)
        await page.locator('#close-model').click()
        assert.deepEqual(writes.filter(({ endpoint }) => ['key', 'type', 'menu'].includes(endpoint)), [], `${where}: no write`)
      }
    }
    // One page, no reload: a prompt after the command center gets its heading, keys and typing back, and the note goes.
    await page.goto(`${origin}/mobile/chat/?session=%2521`)
    await panel.waitFor()
    const yesNo = { id: 'legacy-yes-no', reason: 'permission', text: 'Allow the edit? (y/n)', options: [], menu_verified: false }
    for (const [value, heading, note, terminal, keys] of [
      [attentionFor('unread_locked_44'), 'Codex is blocked here', true, true, []],
      [yesNo, 'Terminal needs input', false, false, ['Up', 'Down', 'Enter', 'Escape', 'Tab', 'y', 'n']],
      [attentionFor('all_120'), 'Agent command center', true, true, []],
    ]) {
      // The page's own refresh shows the new value. refresh() runs one fetch at a time: once none is running, every
      // later fetch starts after this change, so no older answer can land after the heading changed.
      current = { attention: value }
      await page.waitForFunction(() => !refreshing)
      await page.evaluate(() => refresh())
      await page.waitForFunction(text => document.querySelector('#attention > strong')?.textContent === text, heading)
      assert.equal(await page.locator('#attention-note').isVisible(), note, `${heading}: note`)
      assert.equal(await page.locator('#attention-terminal').isVisible(), terminal, `${heading}: Open terminal`)
      assert.equal(await page.locator('#attention-type').isVisible(), !terminal, `${heading}: typing`)
      assert.deepEqual(await page.locator('#attention-keys button:visible').evaluateAll(nodes => nodes.map(node => node.dataset.key)),
        keys, `${heading}: keys`)
    }
    assert.deepEqual(errors, [])
    console.log(`Legacy command center: ${cases.length} screens show their heading and message and offer only Open terminal, at 320 px and 1280 px.`)
  } finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
