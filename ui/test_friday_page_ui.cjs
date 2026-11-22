// The Friday page (src/FridayPage.tsx) and the Live relay banner (src/LiveRelay.tsx) in a real browser, on a fixture page
// with no app or server (B347): Close asks with no time limit and closes only the chat it asked about, focus moves to
// Keep and back, a new chat from a poll drops the question, the call button keeps 4.5:1 text contrast on hover, a held
// prompt's text can be read, and the banner fits at 320 px. No terminal and no real chat is touched.
// Run: cd ui && node test_friday_page_ui.cjs
const fs = require('node:fs')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser, shotsDir } = require('./browser_test_helper.cjs')

const SRC = path.join(__dirname, 'src')
const SHOTS = shotsDir('friday-page')
const ENTRY = `
import { createRoot } from 'react-dom/client'
import { FridayPage } from './FridayPage'
import { LiveRelay } from './LiveRelay'
import { accentFill } from './tones'
const w = window as any
w.calls = []; w.shut = 0; w.accentFill = accentFill
const api: any = async (path: string, body?: unknown) => {
  if (path === 'friday-think') return w.list
  if (path === 'friday-notes') return { topics: w.topics }
  w.calls.push([path, body])
  return { state: 'closed' }
}
const root = createRoot(document.getElementById('root')!)
if (w.relay) root.render(<div className="live" data-tone={w.tone} style={{ padding: 16 }}><LiveRelay thinking={w.relay} onPage={() => { w.paged = true }} /></div>)
else root.render(<FridayPage api={api} calling={false} onCall={() => undefined} onClose={() => { w.shut++ }} />)
`
const PAGE = `<!doctype html><html><head><meta name="viewport" content="width=device-width"></head><body style="margin:0"><div id="root"></div></body></html>`

const chat = (id, pane, title) => ({ id, title, state: 'ready', error: null, folder: `/srv/user/.tether/projects/friday-think/${id}`, context: null,
  started: 1_800_000_000, updated: 1_800_000_100, closed_at: null, chat: { pane, thread: `th-${id}`, name: 'Think' }, asked_close: false,
  turns: [{ n: 1, said: 'Help me plan the weekly review.', skill: null, at: 1, reply: 'Start with decisions.\n\n- One\n- Two', short: 'Start with decisions.', short_cut: false, replied_at: 2 }] })
const listOf = item => ({ open: item.id, chats: [item] })
const T1 = chat('T1', '%5', 'Weekly review'), T2 = chat('T2', '%7', 'Hiring plan')
const DRAFT = 'Build the weekly review page.\nKeep it to one screen.\nShow decisions first.'
const topics = [{ id: 'N1', title: 'Weekly review', chat: 'API Server', state: 'open', notes: [{ text: 'Decisions first.', at: 1 }],
  draft: { state: 'ready', revisions: [{ rev: 2, text: DRAFT, skill: null, summary: 'Shorter, decisions first.', at: 3 }] } }]

// WCAG relative luminance of a CSS colour the browser resolved (any syntax): paint one pixel and read it back.
const CONTRAST = `(([fg, bg]) => {
  const rgb = colour => { const c = document.createElement('canvas'); c.width = c.height = 1; const x = c.getContext('2d'); x.fillStyle = colour; x.fillRect(0, 0, 1, 1); return [...x.getImageData(0, 0, 1, 1).data].slice(0, 3) }
  const lum = colour => rgb(colour).map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4 }).reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0)
  const [a, b] = [lum(fg), lum(bg)].sort((p, q) => q - p)
  return (a + 0.05) / (b + 0.05)
})`

async function main() {
  let browser, page, failed = 0
  const check = (name, ok, why = '') => { if (ok) console.log(`ok ${name}`); else { failed++; console.log(`FAIL ${name} ${why}`) } }
  try {
    const code = esbuild.buildSync({ stdin: { contents: ENTRY, resolveDir: SRC, loader: 'tsx', sourcefile: 'friday-page-harness.tsx' },
      bundle: true, write: false, format: 'iife', jsx: 'automatic', logLevel: 'silent', define: { 'process.env.NODE_ENV': '"production"' },
      loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty' } }).outputFiles[0].text
    const css = ['index.css', 'controls.css', 'Live.css', 'FridayPage.css'].map(file => fs.readFileSync(path.join(SRC, file), 'utf8')).join('\n')
    fs.mkdirSync(SHOTS, { recursive: true })
    browser = await getBrowser()
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('Shared browser has no context or already has three tabs')
    page = await context.newPage()
    page.setDefaultTimeout(5000)
    await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: PAGE }))
    await page.clock.install()
    const open = async (preset, [width, height] = [1280, 900]) => {
      await page.setViewportSize({ width, height })
      await page.goto('http://fixture.invalid/')
      await page.addStyleTag({ content: css })
      await page.evaluate(preset => Object.assign(window, preset), preset)
      await page.addScriptTag({ content: code })
    }
    // useThinkChats reads again when the page becomes visible: the same path as a poll, with no 20 s wait.
    const poll = list => page.evaluate(list => { window.list = list; document.dispatchEvent(new Event('visibilitychange')) }, list)
    const calls = () => page.evaluate(() => window.calls)
    const focused = () => page.evaluate(() => document.activeElement?.textContent)

    // 1. Close asks first, with no timer; Keep takes focus and gives it back.
    await open({ list: listOf(T1), topics: [] })
    await page.getByRole('button', { name: 'Close chat' }).click()
    const question = page.getByRole('group', { name: /Close this chat/ })
    await question.waitFor()
    check('Close asks first and posts nothing', (await calls()).length === 0)
    check('focus moves to Keep', await focused() === 'Keep', await focused())
    await page.clock.runFor(60_000)  // far past the old 5 s disarm, on the test's clock: the question must still be there
    check('the question has no time limit', await question.isVisible())
    await page.getByRole('button', { name: 'Keep', exact: true }).click()
    check('Keep closes the question', await question.count() === 0)
    check('focus returns to Close chat', await focused() === 'Close chat', await focused())

    // 2. A poll that brings another chat drops the question; Close then closes only the chat asked about.
    await page.getByRole('button', { name: 'Close chat' }).click()
    await poll(listOf(T2))
    await page.getByRole('heading', { name: 'Hiring plan' }).waitFor()
    check('a new chat drops the old question', await page.getByRole('group', { name: /Close this chat/ }).count() === 0)
    await page.getByRole('button', { name: 'Close chat' }).click()
    await page.getByRole('button', { name: 'Close', exact: true }).click()
    await page.waitForFunction(() => window.calls.length === 1)
    check('Close posts the identity of the chat it asked about', JSON.stringify(await calls()) === JSON.stringify([['friday-think/close', { id: 'T2', pane: '%7', thread: 'th-T2' }]]), JSON.stringify(await calls()))

    // 3. Text contrast of the call button at rest and on hover (WCAG 1.4.3), in dark and light themes.
    //    'custom': a valid custom layout (accent #888888, text #111111) with the fill tones.ts picks for it.
    for (const theme of ['dark', 'light', 'custom']) {
      await open({ list: listOf(T1), topics: [] })
      await page.evaluate(theme => {
        const root = document.documentElement
        if (theme !== 'custom') { root.setAttribute('data-theme', theme); return }
        root.style.setProperty('--accent-text', '#111111')
        root.style.setProperty('--accent-fill', window.accentFill('#888888', '#111111'))
      }, theme)
      const call = page.locator('.friday-call')
      for (const state of ['rest', 'hover']) {
        if (state === 'hover') await call.hover(); else await page.mouse.move(0, 0)
        const ratio = await call.evaluate((node, fn) => { const s = getComputedStyle(node); return eval(fn)([s.color, s.backgroundColor]) }, CONTRAST)
        check(`call button contrast ${theme} ${state} >= 4.5`, ratio >= 4.5, ratio.toFixed(2))
        // The ratio uses the CSS colours; a filter would change the painted colours after them.
        check(`call button has no filter ${theme} ${state}`, await call.evaluate(node => getComputedStyle(node).filter) === 'none')
      }
    }

    // 4. A held prompt's text can be read on the page.
    await open({ list: listOf(T1), topics })
    await page.getByText('Prompt ready, version 2').click()
    check('the held prompt text shows', (await page.locator('.friday-draft pre').textContent()) === DRAFT)

    // 5. Escape closes the page (the Live window behind it does not take the key).
    await page.keyboard.press('Escape')
    await page.waitForFunction(() => window.shut > 0)
    check('Escape closes the Friday page', true)

    // 6. Shots: the question and a held prompt at 320 and 1280 px; nothing scrolls sideways.
    for (const size of [[320, 700], [1280, 900]]) {
      await open({ list: listOf(T1), topics }, size)
      await page.getByRole('button', { name: 'Close chat' }).click()
      await page.getByText('Prompt ready, version 2').click()
      const wide = await page.evaluate(() => [...document.querySelectorAll('.friday-page *')].some(node => node.getBoundingClientRect().right > innerWidth + 0.5))
      check(`nothing wider than ${size[0]} px`, !wide)
      await page.screenshot({ path: path.join(SHOTS, `friday-close-question-${size[0]}.png`) })
      await page.locator('.friday-draft').scrollIntoViewIfNeeded()
      await page.screenshot({ path: path.join(SHOTS, `friday-held-prompt-${size[0]}.png`) })
    }

    // 7. The relay banner, in Live's two real tones (dark theme; light theme sets data-tone="light"): a long title
    //    ellipsizes inside 320 px, both text lines keep 4.5:1, the name says where it goes, a tap opens the page.
    for (const [theme, tone] of [['dark', undefined], ['light', 'light']]) {
      for (const size of [[320, 200], [1280, 200]]) {
        await open({ tone, relay: { id: 'T1', title: 'Weekly review of the hiring plan, the roadmap and the budget for next quarter' } }, size)
        await page.evaluate(theme => document.documentElement.setAttribute('data-theme', theme), theme)
        const banner = page.getByRole('button', { name: /Talking to Claude about Weekly review/ })
        const box = await banner.boundingBox()
        check(`banner fits at ${size[0]} px (${theme})`, box.x >= 0 && box.x + box.width <= size[0] && box.height >= 44, JSON.stringify(box))
        for (const part of ['b', '.live-relay-text span']) {
          const ratio = await banner.evaluate((node, [fn, part]) => eval(fn)([getComputedStyle(node.querySelector(part)).color, getComputedStyle(node).backgroundColor]), [CONTRAST, part])
          check(`banner ${part} contrast ${theme} >= 4.5`, ratio >= 4.5, ratio.toFixed(2))
        }
        await page.screenshot({ path: path.join(SHOTS, `live-relay-${theme}-${size[0]}.png`) })
        await banner.click()
        check(`banner opens the page at ${size[0]} px (${theme})`, await page.evaluate(() => window.paged === true))
      }
    }
  } catch (error) {
    failed++
    console.log(`FAIL runner ${error.message}`)
  } finally {
    await page?.close().catch(() => undefined)
    await browser?.close().catch(() => undefined)
  }
  console.log(failed ? `friday page: ${failed} failed` : `friday page ok (shots in ${SHOTS})`)
  process.exit(failed ? 1 : 0)
}
main()
