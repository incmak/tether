// A search pick, or a reader near the top, keeps its row in place while the last page of older rows joins above it (B1945).
// The real server reads a seeded transcript. The test holds the last page and slows React's scheduler, so the
// placeholder rows leave in one frame and the new rows come in a later one, as they do in a long chat.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser } = require('./browser_test_helper.cjs')
const { startServer } = require('./tools/verify.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SESSION = '11111111-2222-4333-8444-555555555555'
const PICK = 'Row 40.'

function seed(root) {
  const name = fs.readdirSync(root, { recursive: true }).find(file => path.basename(file) === SESSION + '.jsonl')
  const started = Date.parse('2026-01-06T00:00:00Z')
  const lines = Array.from({ length: 260 }, (_, n) => {
    const role = n % 2 ? 'assistant' : 'user'
    const text = `Row ${n}. ` + 'The server reads one page and keeps each row in place. '.repeat(3 + n % 5)
    return JSON.stringify({
      type: role, uuid: `10000000-0000-4000-8000-${String(n).padStart(12, '0')}`, sessionId: SESSION, cwd: root + '/work',
      timestamp: new Date(started + n * 20000).toISOString(),
      message: { role, content: role === 'user' ? text : [{ type: 'text', text }], ...(role === 'assistant' ? { model: 'claude-fixture', stop_reason: 'end_turn' } : {}) },
    })
  })
  fs.appendFileSync(path.join(root, name), lines.join('\n') + '\n')
}

async function pick(browser, info, width, nearTop) {
  const context = await browser.newContext({ viewport: { width, height: width < 800 ? 640 : 800 }, serviceWorkers: 'block' })
  try {
    await context.addCookies([{ ...info.cookie, url: new URL(info.url).origin }])
    await context.addInitScript(pane => {
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: pane, theme: 'light', voiceOff: true, voiceSound: false }))
      const post = MessagePort.prototype.postMessage
      MessagePort.prototype.postMessage = function (...args) {
        if (window.slowReact) setTimeout(() => post.apply(this, args), 200)
        else post.apply(this, args)
      }
    }, info.pane)
    const page = await context.newPage()
    page.setDefaultTimeout(20000)
    const rows = page.locator('.chat-page .messages [data-msg-id]')
    let read = PICK
    const place = () => page.evaluate(text => {
      const view = document.querySelector('.chat-page .chat-scroll'), row = [...view.querySelectorAll('[data-msg-id]')].find(item => item.innerText.includes(text))
      const top = row.getBoundingClientRect().top - view.getBoundingClientRect().top
      return { top, seen: top > -row.offsetHeight && top < view.clientHeight }
    }, read)
    await page.goto(info.url + '?session=' + encodeURIComponent(info.pane))
    await rows.first().waitFor()
    const hit = await page.evaluate(async ({ pane, text }) => {
      const answer = await (await fetch('/mobile/api/chat?limit=2000&session=' + encodeURIComponent(pane))).json()
      const { id, role, time } = answer.messages.find(message => message.text.startsWith(text))
      return { id, role, time, from_end: 219, snippet: text }
    }, { pane: info.pane, text: PICK })
    await page.route('**/mobile/api/search*', route => route.fulfill({ json: { matches: [hit], total: 1 } }))
    let release, picked = false, last = 0
    const settled = new Promise(done => { release = done })
    await page.route('**/mobile/api/older*', async route => {
      if (new URL(route.request().url()).searchParams.has('until')) picked = true
      else if (picked) { last++; await settled }
      await route.continue()
    })
    await page.getByRole('button', { name: 'Search this chat' }).first().click()
    await page.locator('dialog input[type=search]').last().fill(PICK)
    const result = page.locator('.search-results button').first()
    await result.waitFor()
    await result.click()
    await page.locator('.chat-page .search-hit').waitFor()
    if (nearTop) {
      // The placeholder rows are taller than this scroll offset, so the scroller stops at 0 when they leave.
      await page.locator('.chat-page .chat-scroll').hover()
      await page.mouse.wheel(0, -100000)
      await page.waitForFunction(() => document.querySelector('.chat-page .chat-scroll').scrollTop === 0)
      await page.mouse.wheel(0, 50)
      await page.waitForFunction(() => document.querySelector('.chat-page .chat-scroll').scrollTop === 50)
      assert.ok(await page.locator('.older-rows').evaluate(rows => rows.offsetHeight > 50))
      read = (await rows.first().innerText()).match(/Row \d+\./)[0]
    }
    const before = await place()
    assert.equal(before.seen, true, `${read} shows at ${width}`)
    assert.equal(await page.locator('.older-rows').count(), 1, 'the last page is still on its way')
    await page.evaluate(() => { window.slowReact = true })
    release()
    await rows.filter({ hasText: 'Row 0.' }).waitFor({ state: 'attached' })
    await page.waitForTimeout(700)
    const after = await place()
    assert.equal(await page.locator('.older-rows').count(), 0)
    assert.ok(last > 0, 'the last page came on its own after the pick')
    assert.ok(Math.abs(after.top - before.top) <= 2, `${read} stays in place at ${width}: ${JSON.stringify({ before, after })}`)
  } finally { await context.close() }
}

test('the row in view stays in place while the last older page joins', { timeout: 110000 }, async t => {
  const server = startServer(dist)
  t.after(() => server.stop())
  const info = await server.ready
  seed(info.root)
  const browser = await getBrowser({ local: true })
  t.after(() => browser.close())
  for (const width of [320, 1280]) {
    await t.test(`a search pick at ${width}`, () => pick(browser, info, width))
    await t.test(`a reader near the top at ${width}`, () => pick(browser, info, width, true))
  }
})
