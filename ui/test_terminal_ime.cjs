const assert = require('node:assert/strict')
const path = require('node:path')
const esbuild = require('esbuild')
const { devices } = require('playwright-core')
const { getBrowser } = require('./browser_test_helper.cjs')
const { desktopLinux, tabletDesktopSite, androidClientHint, assertBrowserIdentity } = require('./android_browser_test_helper.cjs')
const { origin, livePath, textarea, stubTtyd, waitForTerminal, androidIme, assertPane, replayGboard } = require('./terminal_ime_test_helper.cjs')

const stock = process.argv.includes('--stock')

async function open(context, identity) {
  const page = await context.newPage()
  if (identity) {
    const cdp = await context.newCDPSession(page)
    await cdp.send('Emulation.setUserAgentOverride', identity)
  }
  await stubTtyd(page)
  await page.goto(origin + livePath)
  if (identity) await assertBrowserIdentity(page, identity)
  await waitForTerminal(page)
  return page
}

async function paste(page, text) {
  await page.locator(textarea).evaluate((el, text) => {
    const clipboardData = new DataTransfer()
    clipboardData.setData('text/plain', text)
    el.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData }))
  }, text)
}

async function gboard(page) {
  return replayGboard(page, await androidIme(page), stock)
}

async function hardwareKeyboard(page) {
  await page.keyboard.type('Hello')
  return assertPane(page, 'Hello')
}

async function desktopTypingAndPaste(page) {
  assert.equal(await page.evaluate(() => window.__tetherIme), undefined)
  await page.keyboard.type('hello')
  await paste(page, ' paste')
  return assertPane(page, 'hello paste')
}

async function pasteAndBlur(page) {
  const { insert } = await androidIme(page)
  await insert('one')
  await paste(page, ' two')
  await insert(' three')
  await page.locator(textarea).blur()
  await page.locator(textarea).focus()
  await insert(' four')
  return assertPane(page, 'one two three four')
}

const cases = [
  ['Gboard re-composes an earlier word', gboard],
  ['suggestion replaces a word of the same length', async page => {
    const { compose, insert } = await androidIme(page)
    await insert('teh ')
    await compose('the ', 0, 4)
    await insert('the ')
    return assertPane(page, 'the ')
  }],
  ['backspace shrinks the composition', async page => {
    const { compose, insert } = await androidIme(page)
    await compose('book')
    await assertPane(page, 'book')
    await compose('boo')
    await insert('boo')
    return assertPane(page, 'boo')
  }],
  ['glide typing commits a word and a space', async page => {
    const { insert } = await androidIme(page)
    await insert('swipe')
    await insert(' ')
    return assertPane(page, 'swipe ')
  }],
  ['deleting a composed emoji sends one DEL', async page => {
    const { compose } = await androidIme(page)
    await compose('🙂')
    await compose('')
    const pane = await assertPane(page, '')
    assert.equal(pane.data, '🙂\x7f')
    return pane
  }],
  ['Enter submits once and the next word starts a new line', async page => {
    const { insert } = await androidIme(page)
    await insert('first')
    await page.keyboard.press('Enter')
    assert.equal(await page.locator(textarea).inputValue(), '')
    await insert('next')
    const pane = await assertPane(page, 'next', ['first'])
    assert.equal(pane.data, 'first\rnext')  // the pane model drops a DEL on an empty line; the raw bytes do not
    return pane
  }],
  ['after a key from the key row, autocorrect does not delete at the new place', async page => {
    const { insert } = await androidIme(page)
    await insert('teh')
    await page.evaluate(selector => {
      window.terminalIme.terminalInput(window.term)('\r')
      document.querySelector(selector).dispatchEvent(new Event(window.terminalIme.KEY_SENT))
    }, textarea)
    await insert('the ')
    const pane = await assertPane(page, 'the ', ['teh'])
    assert.equal(pane.data, 'teh\rthe ')
    return pane
  }],
  ['Android hardware keyboard sends each character once', hardwareKeyboard],
  ['desktop typing and paste use xterm', desktopTypingAndPaste, 'desktop'],
  ['a missing send API warns and leaves xterm active', async page => {
    assert.equal(await page.evaluate(() => window.__tetherIme), undefined)
    await page.keyboard.type('hello')
    return assertPane(page, 'hello')
  }, 'missing'],
  ['paste and blur clear the Android textarea without replaying it', pasteAndBlur],
  ['the public send API takes precedence over the internal API', async page => {
    const { insert } = await androidIme(page)
    await insert('public')
    assert.equal(await page.evaluate(() => window.publicSends), 1)
    return assertPane(page, 'public')
  }, 'public'],
  ['desktop-site tablet re-composes an earlier word', gboard, 'tablet', tabletDesktopSite],
  ['desktop-site tablet sends hardware keystrokes once', hardwareKeyboard, 'tablet', tabletDesktopSite],
  ['desktop-site tablet clears the textarea on paste and blur', pasteAndBlur, 'tablet', tabletDesktopSite],
  ['Android client hint alone enables recomposition', gboard, 'tablet', androidClientHint],
  ['touch-only Linux desktop typing and paste use xterm', async page => {
    assert.equal(await page.evaluate(() => navigator.maxTouchPoints > 0 && matchMedia('(pointer: coarse)').matches), true)
    return desktopTypingAndPaste(page)
  }, 'desktop', desktopLinux],
]

async function install(page, patch, mode) {
  const warnings = []
  page.on('console', message => {
    if (message.type() === 'warning') warnings.push(message.text())
  })
  await page.addScriptTag({ content: patch })
  const installed = await page.evaluate(mode => {
    const term = window.term
    if (mode === 'missing') {
      window.terminalIme.installTerminalIme(window, { element: term.element })
    } else {
      if (mode === 'public') {
        const core = term._core.coreService
        window.publicSends = 0
        term.input = function (data, wasUserInput) {
          if (this !== term || wasUserInput !== true) throw new Error('Wrong public input arguments')
          window.publicSends++
          core.triggerDataEvent(data, wasUserInput)
        }
      }
      window.terminalIme.installTerminalIme(window, term)
      window.terminalIme.installTerminalIme(window, term)
    }
    return window.__tetherIme
  }, mode)
  if (mode === 'missing') {
    assert.ok(warnings.some(warning => /IME fix is off.*ttyd 1\.7\.4/.test(warning)), JSON.stringify(warnings))
  }
  return installed
}

async function main() {
  const patch = stock ? null : esbuild.buildSync({
    entryPoints: [path.join(__dirname, 'src/terminalIme.ts')],
    bundle: true, format: 'iife', globalName: 'terminalIme', write: false,
  }).outputFiles[0].text
  const browser = await getBrowser({ local: true })
  try {
    for (const [name, run, mode, identity] of stock ? cases.slice(0, 1) : cases) {
      const device = mode === 'desktop' || identity ? devices['Desktop Chrome'] : devices['Pixel 7']
      const viewport = mode === 'desktop' ? device.viewport : { ...device.viewport, width: 320 }
      const context = await browser.newContext({ ...device, viewport, hasTouch: !!identity || device.hasTouch, serviceWorkers: 'block' })
      try {
        const page = await open(context, identity)
        const installed = patch ? await install(page, patch, mode) : undefined
        const { line, submitted } = await run(page)
        if (patch && mode !== 'desktop' && mode !== 'missing') assert.equal(installed, true, 'the Android IME fix installs')
        console.log(`ok ${name} ${JSON.stringify({ line, submitted })}`)
      } catch (error) {
        console.error(`FAIL ${name}`, error)
        process.exitCode = 1
      } finally {
        await context.close()
      }
    }
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
