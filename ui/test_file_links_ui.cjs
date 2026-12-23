// file:// Markdown links in a chat reply, clicked in a real browser on a fixture page with no app or server: the real
// Markdown component (src/Messages.tsx) hands each path to the file viewer, and the page never reloads or opens a tab.
// The Friday page has no viewer, so the same links are plain text there.
// Run: cd ui && node test_file_links_ui.cjs
const assert = require('node:assert/strict')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser } = require('./browser_test_helper.cjs')

const ENTRY = `
import { createRoot } from 'react-dom/client'
import { TextMessagePartProvider } from '@assistant-ui/react'
import { FridayPage } from './FridayPage'
import { FilePane, MediaOpener } from './MediaLink'
import { Markdown } from './Messages'
const w = window as any
w.opened = []
const list = { open: 'T1', chats: [{ id: 'T1', title: 'Links', state: 'ready', error: null, folder: '/srv/t1', context: null, started: 1, updated: 1,
  closed_at: null, chat: null, turns: [{ n: 1, said: 'Links?', skill: null, at: 1, reply: w.reply, short: '', short_cut: false, replied_at: 2 }] }] }
const api: any = async (path: string) => path === 'friday-think' ? list : { topics: [] }
createRoot(document.getElementById('root')!).render(w.friday
  ? <FridayPage api={api} calling={false} onCall={() => undefined} onClose={() => undefined} />
  : <FilePane.Provider value="%1"><MediaOpener.Provider value={(...args) => { w.opened.push(args) }}>
    <TextMessagePartProvider text={w.reply}><Markdown /></TextMessagePartProvider></MediaOpener.Provider></FilePane.Provider>)
`
const REPLY = ['[foo.png](file:///path/to/foo.png)', '[bar.ts](file:///path/to/bar.ts#L12-L20)', '[spaced.md](file:///path/to/my%20notes%232.md)',
  '[site](https://example.com/)', '[full ref][X]', '[short]', '[web ref][w]',
  '[x]: file:///path/to/ref.ts#L4\n[x]: file:///path/to/second.ts\n[short]: file:///path/to/short.md\n[w]: https://example.org/'].join('\n\n')

async function main() {
  const code = esbuild.buildSync({ stdin: { contents: ENTRY, resolveDir: path.join(__dirname, 'src'), loader: 'tsx', sourcefile: 'file-links-harness.tsx' },
    bundle: true, write: false, outdir: 'out', format: 'iife', jsx: 'automatic', logLevel: 'silent',
    define: { 'process.env.NODE_ENV': '"production"', 'import.meta.env': '{}' },
    loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty' } }).outputFiles[0].text
  const browser = await getBrowser()
  let page
  try {
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('Shared browser has no context or already has three tabs')
    page = await context.newPage()
    page.setDefaultTimeout(5000)
    let loads = 0, popups = 0
    page.on('popup', () => { popups++ })
    await page.route('**/*', route => {
      if (route.request().resourceType() !== 'document') return route.fulfill({ json: { results: {} } })
      loads++
      return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="root"></div>' })
    })
    const show = async friday => {
      await page.goto('http://fixture.invalid/chat/')
      await page.evaluate(preset => Object.assign(window, preset), { reply: REPLY, friday })
      await page.addScriptTag({ content: code })
      await page.getByText('foo.png', { exact: true }).waitFor()
    }

    await show(false)
    for (const name of ['foo.png', 'bar.ts', 'spaced.md', 'full ref', 'short']) await page.getByText(name, { exact: true }).click()
    assert.deepEqual(await page.evaluate(() => window.opened.map(([path, kind, line]) => [path, kind, line ?? null])), [
      ['/path/to/foo.png', 'image', null], ['/path/to/bar.ts', 'text', 12], ['/path/to/my notes#2.md', 'text', null],
      ['/path/to/ref.ts', 'text', 4], ['/path/to/short.md', 'text', null]])
    assert.equal(await page.getByText('web ref', { exact: true }).getAttribute('href'), 'https://example.org/')
    assert.equal(page.url(), 'http://fixture.invalid/chat/')
    assert.deepEqual([loads, popups], [1, 0])

    await show(true)
    for (const name of ['foo.png', 'bar.ts', 'full ref']) await page.getByText(name, { exact: true }).click()
    assert.deepEqual(await page.locator('.friday-claude a').evaluateAll(links => links.map(link => link.getAttribute('href'))),
      ['https://example.com/', 'https://example.org/'], 'only the web links are links')
    assert.equal(page.url(), 'http://fixture.invalid/chat/')
    assert.deepEqual([loads, popups], [2, 0])
    console.log('File links: clicks open the viewer with path and line; no reload, no new tab; plain text on the Friday page')
  } finally {
    await page?.close().catch(() => undefined)
    await browser.close().catch(() => undefined)
  }
}
main().then(() => process.exit(0), error => { console.error(error); process.exit(1) })
