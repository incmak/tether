const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

const fixture = fs.readFileSync(path.join(__dirname, 'fixtures/ttyd-1.7.4/index.html'), 'utf8')
const origin = 'https://ttyd.test'
const livePath = '/terminal/live/'
const textarea = '.xterm-helper-textarea'

async function stubTtyd(page) {
  page.setDefaultTimeout(5000)
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.origin === origin && url.pathname === livePath) {
      return route.fulfill({ contentType: 'text/html', body: fixture })
    }
    if (url.origin === origin && url.pathname === livePath + 'token') {
      return route.fulfill({ json: { token: '' } })
    }
    return route.abort()
  })
  await page.addInitScript(() => {
    window.sentFrames = []
    window.WebSocket = class extends EventTarget {
      static OPEN = 1
      readyState = 0

      constructor() {
        super()
        queueMicrotask(() => {
          this.readyState = WebSocket.OPEN
          this.dispatchEvent(new Event('open'))
          const data = new TextEncoder().encode('2{}').buffer
          this.dispatchEvent(new MessageEvent('message', { data }))
        })
      }

      send(data) {
        window.sentFrames.push(Array.from(data))
      }
    }
  })
}

async function waitForTerminal(target) {
  await target.waitForFunction(selector => window.term && document.activeElement?.matches(selector), textarea)
}

async function androidIme(page) {
  const cdp = await page.context().newCDPSession(page)
  // Keep xterm's deferred 229 check after the trusted edit, as when Android delivers both together.
  await page.clock.install()
  const pause = async () => {
    const now = await page.evaluate(() => Date.now())
    await page.clock.pauseAt(now + 1000)
  }
  await pause()
  const edit = async (method, params) => {
    const key = { key: 'Process', windowsVirtualKeyCode: 229, nativeVirtualKeyCode: 229 }
    await cdp.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', ...key })
    await cdp.send(method, params)
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', ...key })
    await page.clock.runFor(1)
  }
  return {
    pause,
    compose: (text, replacementStart, replacementEnd) => edit('Input.imeSetComposition', {
      text, selectionStart: text.length, selectionEnd: text.length, replacementStart, replacementEnd,
    }),
    insert: text => edit('Input.insertText', { text }),
  }
}

async function assertPane(target, line, submitted = []) {
  const frames = await target.evaluate(() => window.sentFrames)
  const data = frames.filter(frame => frame[0] === 48)
    .map(frame => Buffer.from(frame.slice(1)).toString('utf8')).join('')
  const pane = { line: '', submitted: [], data }
  let draft = []
  for (const char of data) {
    if (char === '\x7f') draft.pop()
    else if (char === '\r') {
      pane.submitted.push(draft.join(''))
      draft = []
    } else draft.push(char)
  }
  pane.line = draft.join('')
  assert.deepEqual({ line: pane.line, submitted: pane.submitted }, { line, submitted }, JSON.stringify(pane))
  return pane
}

const selectDraft = target => target.locator(textarea).evaluate(el => el.select())

async function replayGboard(target, { compose, insert }, stock) {
  for (const text of ['w', 'wh', 'wha', 'what']) {
    await compose(text)
    if (!stock) await assertPane(target, text)
  }
  await insert('what')
  await insert(' ')
  // Re-open the earlier word, then let the IME replace the draft with a suggestion.
  await compose('what', 0, 4)
  await insert('what')
  await selectDraft(target)
  await insert("what's ")
  await selectDraft(target)
  await insert('whats on ')
  await compose('what ', 0, 9)
  await insert('what ')
  await compose('m')
  await insert('m')
  return assertPane(target, 'what m')
}

module.exports = { origin, livePath, textarea, stubTtyd, waitForTerminal, androidIme, assertPane, replayGboard }
