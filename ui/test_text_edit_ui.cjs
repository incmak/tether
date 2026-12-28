// The text editor never loses typed text and never writes it to another file (B1045): the real TextViewer
// (src/TextViewer.tsx) with both editors in a real browser, on a fixture page with no app or server. Saves go to a mock disk.
// Run: cd ui && node test_text_edit_ui.cjs
const assert = require('node:assert/strict')
const { createHash } = require('node:crypto')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser } = require('./browser_test_helper.cjs')

const ENTRY = `
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { TextViewer } from './TextViewer'
function Harness() {
  const [file, setFile] = useState<any>(null)
  ;(window as any).show = (path: string) => setFile({ path, url: '/raw?path=' + encodeURIComponent(path), repo: false, edit: true })
  return <TextViewer file={file} close={() => setFile(null)} />
}
createRoot(document.getElementById('root')!).render(<Harness />)
`
const sha = text => createHash('sha256').update(text).digest('hex')
// Rich writes this note in another style (- lists, ** bold), so a wrong "changed" answer shows in the text.
const NOTE = '* one\n* two\n\n__bold__ end\n'

async function main() {
  const code = esbuild.buildSync({ stdin: { contents: ENTRY, resolveDir: path.join(__dirname, 'src'), loader: 'tsx', sourcefile: 'text-edit-harness.tsx' },
    bundle: true, write: false, outdir: 'out', format: 'iife', jsx: 'automatic', logLevel: 'silent',
    define: { 'process.env.NODE_ENV': '"production"', 'import.meta.env': '{}' },
    loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty' } }).outputFiles[0].text
  const browser = await getBrowser()
  let page
  const failures = []
  try {
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('Shared browser has no context or already has three tabs')
    page = await context.newPage()
    page.setDefaultTimeout(5000)
    let disk, writes, hold, confirms, accept
    page.on('dialog', dialog => {
      if (dialog.type() === 'beforeunload') return dialog.accept()  // the next check's goto
      confirms.push(dialog.message()); return accept ? dialog.accept() : dialog.dismiss()
    })
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (request.resourceType() === 'document') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="root"></div>' })
      const saving = url.pathname === '/mobile/api/files/save'
      const wait = hold[saving ? 'save' : 'read']
      if (wait) { wait.arrived(); await wait.released }
      if (!saving) return route.fulfill({ contentType: 'text/plain', body: disk[url.searchParams.get('path')] ?? '' })
      const { path: target, text, base } = request.postDataJSON()
      if (sha(disk[target]) !== base) return route.fulfill({ status: 409, json: { error: 'The file changed on disk.', code: 'changed' } })
      disk[target] = text
      writes.push([target, text])
      return route.fulfill({ json: { base: sha(text) } })
    })
    // Hold the next requests of one kind until release().
    const holdNext = kind => {
      let arrived, release
      const seen = new Promise(resolve => { arrived = resolve })
      const released = new Promise(resolve => { release = resolve })
      hold[kind] = { arrived, released }
      return { seen, release: () => { delete hold[kind]; release() } }
    }
    const button = name => page.locator('.text-viewer[open]').getByRole('button', { name, exact: true })
    const rich = page.locator('.rich-doc'), source = page.locator('.cm-content')
    const sourceText = () => source.locator('.cm-line').allTextContents().then(lines => lines.join('\n'))
    const show = async (file, editor = rich) => {
      await page.evaluate(target => window.show(target), file)
      await page.getByRole('textbox', { name: `Edit ${file.split('/').pop()}` }).waitFor()
      await editor.waitFor()
    }
    const toSource = async () => { await button('Source').click(); await source.waitFor() }
    const toRich = async () => { await button('Rich').click(); await rich.waitFor() }
    // Type at the end of the open editor.
    const type = async (editor, text) => { await editor.focus(); await page.keyboard.press('ControlOrMeta+End'); await page.keyboard.type(text) }
    // Type in Rich and press a button in the next task, before the editor's 150 ms change report.
    const typeThenPress = (text, name) => rich.evaluate(async (doc, [text, name]) => {
      doc.focus()
      getSelection().selectAllChildren(doc.lastElementChild)
      getSelection().collapseToEnd()
      await new Promise(resolve => setTimeout(resolve))
      document.execCommand('insertText', false, text)
      await new Promise(resolve => setTimeout(resolve))
      ;[...document.querySelectorAll('.text-viewer[open] button')].find(button => button.textContent === name).click()
    }, [text, name])
    // Whether leaving the page now would warn. After an edit it asks in the next task, before the editor's 150 ms change report.
    const warns = (edit = null) => page.evaluate(async edit => {
      if (edit) {
        const doc = document.querySelector('.text-viewer[open] :is(.rich-doc, .cm-content)')
        doc.focus()
        getSelection().selectAllChildren(doc.lastElementChild)
        getSelection().collapseToEnd()
        await new Promise(resolve => setTimeout(resolve))
        document.execCommand('insertText', false, edit)
        await new Promise(resolve => setTimeout(resolve))
      }
      return !dispatchEvent(new Event('beforeunload', { cancelable: true }))
    }, edit)
    const check = async (name, run) => {
      disk = { '/n/a.md': NOTE, '/n/b.md': 'Note B\n' }; writes = []; hold = {}; confirms = []; accept = true
      await page.goto('http://fixture.invalid/chat/')
      await page.addScriptTag({ content: code })
      await page.waitForFunction(() => window.show)
      try { await run(); console.log(`ok   ${name}`) } catch (error) { failures.push(name); console.log(`FAIL ${name}\n     ${String(error.message).split('\n').slice(0, 12).join('\n     ')}`) }
    }

    await check('Rich and back with no edit keeps the file text', async () => {
      await show('/n/a.md')
      await toSource()
      assert.equal(await sourceText(), NOTE)
      assert.ok(await button('Save').isDisabled())
      await toRich()
      await toSource()
      assert.equal(await sourceText(), NOTE)
    })
    await check('text typed just before Rich to Source stays', async () => {
      await show('/n/a.md')
      await typeThenPress(' fast', 'Source')
      await source.waitFor()
      assert.match(await sourceText(), /end fast/)
      await button('Save').click()
      await button('Saved').waitFor()
      assert.match(disk['/n/a.md'], /end fast/)
    })
    await check('Done just after typing in Rich asks first', async () => {
      accept = false
      await show('/n/a.md')
      await typeThenPress(' fast', 'Done')
      assert.deepEqual(confirms, ['Discard unsaved changes?'])
      assert.match(await rich.textContent(), /end fast/)
    })
    for (const view of ['Rich', 'Source']) await check(`text typed in ${view} during Save stays unsaved and survives a view switch`, async () => {
      const editor = view === 'Rich' ? rich : source
      await show('/n/a.md')
      if (view === 'Source') await toSource()
      await type(editor, 'first')
      const save = holdNext('save')
      await button('Save').click()
      await save.seen
      await type(editor, ' second')
      save.release()
      await button('Save').and(page.locator(':enabled')).waitFor()
      assert.match(disk['/n/a.md'], /first/)
      assert.doesNotMatch(disk['/n/a.md'], /second/)
      if (view === 'Rich') await toSource(); else await toRich()
      assert.match(await (view === 'Rich' ? source : rich).textContent(), /first second/)
      await button('Save').click()
      await button('Saved').waitFor()
      assert.match(disk['/n/a.md'], /first second/)
      assert.ok(await button('Saved').isDisabled())
    })
    await check('a view switch during Save ends saved, with no edits lost', async () => {
      await show('/n/a.md')
      await toSource()
      await type(source, 'first')
      const save = holdNext('save')
      await button('Save').click()
      await save.seen
      await toRich()
      save.release()
      await button('Saved').waitFor()
      assert.equal(disk['/n/a.md'], NOTE + 'first')
      await toSource()
      assert.equal(await sourceText(), NOTE + 'first')
    })
    await check('Keep mine for a closed note does not write the next note\'s draft', async () => {
      await show('/n/a.md')
      await type(rich, 'draft A')
      disk['/n/a.md'] = 'Changed on disk\n'
      await button('Save').click()
      const read = holdNext('read')
      await button('Keep mine').click()
      await read.seen
      await button('Done').click()
      await page.locator('.text-viewer[open]').waitFor({ state: 'detached' })
      delete hold.read
      await show('/n/b.md')
      await type(rich, ' draft B')
      const settled = page.waitForResponse(response => response.url().includes('a.md'))
      read.release()
      await settled
      await button('Save').click()
      await button('Saved').waitFor()
      assert.deepEqual(writes, [['/n/b.md', 'Note B draft B\n']])
      assert.equal(disk['/n/a.md'], 'Changed on disk\n')
    })
    await check('a save that ends after its note closed leaves the next note\'s draft alone', async () => {
      await show('/n/a.md')
      await type(rich, 'draft A')
      const save = holdNext('save')
      await button('Save').click()
      await save.seen
      await button('Done').click()
      await page.locator('.text-viewer[open]').waitFor({ state: 'detached' })
      delete hold.save
      await show('/n/b.md')
      await type(rich, ' draft B')
      await button('Save').and(page.locator(':enabled')).waitFor()
      const settled = page.waitForResponse(response => response.url().includes('/files/save'))
      save.release()
      await settled
      assert.match(await rich.textContent(), /Note B draft B/)
      await button('Save').click()
      await button('Saved').waitFor()
      assert.equal(disk['/n/b.md'], 'Note B draft B\n')
    })
    await check('Keep mine writes the draft, with text typed while it reads the disk', async () => {
      await show('/n/a.md')
      await toSource()
      await type(source, 'mine')
      disk['/n/a.md'] = 'Changed on disk\n'
      await button('Save').click()
      const read = holdNext('read')
      await button('Keep mine').click()
      await read.seen
      await type(source, ' more')
      read.release()
      await button('Saved').waitFor()
      assert.equal(disk['/n/a.md'], NOTE + 'mine more')
    })
    await check('Keep mine pressed after Load disk version keeps the draft', async () => {
      await show('/n/a.md')
      await toSource()
      await type(source, 'mine')
      disk['/n/a.md'] = 'Changed on disk\n'
      await button('Save').click()
      const read = holdNext('read')
      await button('Load disk version').click()
      await read.seen
      await button('Keep mine').click()
      read.release()
      await button('Saved').waitFor()
      assert.equal(disk['/n/a.md'], NOTE + 'mine')
    })
    for (const view of ['Rich', 'Source']) await check(`leaving the page warns at once after typing in ${view}, and only with unsaved text`, async () => {
      const editor = view === 'Rich' ? rich : source
      await show('/n/a.md')
      if (view === 'Source') await toSource()
      assert.equal(await warns(), false, 'nothing changed')
      assert.equal(await warns(' fast'), true, 'just typed')
      assert.match(await editor.textContent(), /fast/)
      await button('Save').and(page.locator(':enabled')).waitFor()
      assert.equal(await warns(), true, 'typed a while ago')
      await editor.focus()
      await page.keyboard.press('ControlOrMeta+z')
      assert.doesNotMatch(await editor.textContent(), /fast/)
      assert.equal(await warns(), false, 'undone')
      await type(editor, ' kept')
      if (view === 'Rich') await toSource(); else await toRich()
      assert.equal(await warns(), true, 'carried to the other view')
      await button('Save').click()
      await button('Saved').waitFor()
      assert.equal(await warns(), false, 'saved')
      assert.equal(await warns(' more'), true, 'typed after a save')
      await button('Done').click()
      await page.locator('.text-viewer[open]').waitFor({ state: 'detached' })
      assert.equal(await warns(), false, 'done')
    })
    await check('text typed in Rich and undone as a save ends leaves nothing to save', async () => {
      await show('/n/a.md')
      await toSource()
      await type(source, 'first')
      const save = holdNext('save')
      await button('Save').click()
      await save.seen
      await toRich()
      // The save ends between the edit and its undo, all inside the editor's 150 ms.
      await page.evaluate(() => {
        const answer = Response.prototype.json
        Response.prototype.json = async function () {
          const data = await answer.call(this)
          const doc = document.querySelector('.rich-doc')
          doc.focus()
          document.execCommand('insertText', false, 'x')
          setTimeout(() => doc.dispatchEvent(new KeyboardEvent('keydown', { key: 'z', ctrlKey: true, metaKey: /Mac/.test(navigator.platform), bubbles: true, cancelable: true })), 60)
          return data
        }
      })
      save.release()
      await button('Saved').and(page.locator(':disabled')).waitFor()
      assert.equal(disk['/n/a.md'], NOTE + 'first')
      assert.match(await rich.textContent(), /^one/)
    })
    if (failures.length) throw new Error(`${failures.length} failed: ${failures.join('; ')}`)
    console.log('Text editor: no typed text is lost or written to another file')
  } finally {
    await page?.close().catch(() => undefined)
    await browser.close().catch(() => undefined)
  }
}
main().then(() => process.exit(0), error => { console.error(error.message); process.exit(1) })
