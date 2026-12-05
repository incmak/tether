// The held-notes sheet (src/HeldNotes.tsx with src/Live.css) in a real browser, on a fixture page with no app or
// server: an armed button disarms when the list changes (after a 409 and after a refresh), "Clear topic" posts
// {id, count, texts}, a note drop posts its id and number, focus never hides under the sheet's top row (WCAG 2.4.11), and an emptied list closes the sheet so a
// later note shows the chip, not an open sheet. No terminal and no real note is touched.
// Run: cd ui && node test_held_notes_ui.cjs
const fs = require('node:fs')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser, shotsDir } = require('./browser_test_helper.cjs')

const SRC = path.join(__dirname, 'src')
const SHOTS = shotsDir('held-notes')
const ENTRY = `
import { createRoot } from 'react-dom/client'
import { useEffect, useState } from 'react'
import { HeldNotes } from './HeldNotes'
import { NOTES_PATH, useHeldNotes } from './fridayNotes'
const w = window as any
// Counts the focusin listeners on document. The shared browser allows no CDP session, so DOMDebugger is not available.
// It keys by listener and ignores the capture flag: the drop's listener has none.
const focusins = new Set<unknown>()
const addListener = document.addEventListener.bind(document), removeListener = document.removeEventListener.bind(document)
document.addEventListener = ((type: string, listener: any, options?: any) => {
  if (type === 'focusin') focusins.add(listener)
  addListener(type, listener, options)
}) as typeof document.addEventListener
document.removeEventListener = ((type: string, listener: any, options?: any) => {
  if (type === 'focusin') focusins.delete(listener)
  removeListener(type, listener, options)
}) as typeof document.removeEventListener
w.focusins = () => focusins.size
w.listing = []; w.calls = []; w.failListing = false
w.onDrop = ({ id, note_id, text, count, texts }) => {
  const topic = w.listing.find(item => item.id === id)
  const changed = () => { throw new Error('Those notes changed. Look at the list again.') }
  if (!topic) changed()
  if (note_id !== undefined) {
    const note = topic.notes.find(item => item.id === note_id)
    if (!note || note.text !== text) changed()
    topic.notes = topic.notes.filter(item => item.id !== note_id)
    if (topic.notes.length) return { ok: true }
  } else if (count !== topic.notes.length || !topic.notes.every((note, index) => note.text === texts?.[index])) {
    changed()
  }
  w.listing = w.listing.filter(item => item.id !== id)
  return { ok: true }
}
w.reads = 0; w.readDone = new Set(); w.receipts = []
w.onList = () => ({ topics: w.listing })
// Moves focus after the microtasks queued so far have run (the drop refresh answer and the end of the drop), in the
// same task, so React has not rendered the result yet. \`busy\`: the remove buttons were still disabled then.
w.settle = (selector: string) => new Promise(resolve => {
  let hops = 0
  const hop = () => {
    if (++hops < 1000) { queueMicrotask(hop); return }
    const busy = !!document.querySelector('.live-held-remove:disabled')
    const target = document.querySelector(selector) as HTMLElement | null
    target?.focus()
    resolve({ busy, moved: !!target && document.activeElement === target })
  }
  queueMicrotask(hop)
})
const api: any = async (path: string, body?: unknown) => {
  if (path === NOTES_PATH) {
    const read = ++w.reads
    try {
      if (w.holdListing) {
        w.holdListing = false
        return await new Promise(resolve => { w.releaseListing = topics => resolve({ topics }) })
      }
      if (w.failListing) throw new Error('Listing unavailable.')
      return await w.onList()
    } finally { w.readDone.add(read) }
  }
  w.calls.push([path, body])
  return w.onDrop(body)
}
const focusControls = () => document.getElementById('talk')?.focus()
function Harness() {
  const notes = useHeldNotes(api)
  const [show, setShow] = useState(null)
  useEffect(() => {
    w.refresh = notes.refresh
    w.showDraft = ({ id, rev }) => {
      const read = w.reads + 1
      setShow({ id, rev, onShown: () => {
        const text = document.querySelector('[data-shown="true"] .live-held-draft-text')
        w.receipts.push({ id, rev, text: text?.textContent })
      } })
      return read
    }
  }, [notes.refresh])
  return <HeldNotes api={api} topics={notes.topics} read={notes.read} sent={notes.sent} refresh={notes.refresh} onEmpty={focusControls} show={show} />
}
const root = createRoot(document.getElementById('root')!)
w.unmount = () => root.unmount()
root.render(<Harness />)
`
const PAGE = `<!doctype html><html><head><meta name="viewport" content="width=device-width"></head>
<body style="margin:0"><div class="live" style="position:relative;height:100vh;display:flex;flex-direction:column;justify-content:flex-end;align-items:center">
<div class="live-center" style="margin-bottom:80px"><div id="root"></div></div>
<div class="live-controls" style="position:absolute;bottom:8px"><button id="talk">Talk</button><button id="other">Other</button></div></div></body></html>`

const now = 1_800_000_000
const note = (text, n, time = n) => ({ id: `N${n}`, text, at: now + time })
const topic = (id, title, notes) => ({ id, title, chat: '', notes, state: 'open' })
const two = [
  topic('T1', 'Urgent Call Spec', [note('Ring for 30 seconds.', 1), note('Use the existing Twilio account.', 2)]),
  topic('T2', 'Blog ideas', [note('Write about voice-first control.', 3)]),
]
const twins = [topic('T1', 'Urgent Call Spec', [note('Ring twice.', 1), note('Ring twice.', 2, 1), note('Use Twilio.', 3, 2)])]
const apart = [topic('T1', 'Urgent Call Spec', [note('Ring twice.', 1), note('Use Twilio.', 2, 1), note('Ring twice.', 3, 1)])]
const shiftedTwins = [topic('T1', 'Urgent Call Spec', [note('Ring twice.', 1), note('Call Ana.', 2, 1), note('Ring twice.', 3, 1), note('Use Twilio.', 4, 2)])]
const threeTwins = [note('Twin', 1), note('Between', 2), note('Twin', 3, 1), note('After', 4, 3), note('Twin', 5, 1), note('End', 6, 4)]
const exactTwins = [note('Twin', 1), note('Twin', 2, 1), note('Twin', 3, 1)]
const distinct = [note('A', 1), note('B', 2), note('C', 3)]
const long = [topic('T1', 'Urgent Call Spec', Array.from({ length: 14 }, (_, n) => note(`Note ${n + 1}: ring for 30 seconds, then fall back to a push.`, n + 1)))]

async function main() {
  let browser, page, failed = 0
  const check = (name, ok, why = '') => { if (ok) console.log(`ok ${name}`); else { failed++; console.log(`FAIL ${name} ${why}`) } }
  try {
    const code = esbuild.buildSync({ stdin: { contents: ENTRY, resolveDir: SRC, loader: 'tsx', sourcefile: 'held-harness.tsx' },
      bundle: true, write: false, format: 'iife', jsx: 'automatic', logLevel: 'silent', define: { 'process.env.NODE_ENV': '"production"' },
      loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty' } }).outputFiles[0].text
    const css = ['index.css', 'Live.css'].map(file => fs.readFileSync(path.join(SRC, file), 'utf8')).join('\n')
    fs.mkdirSync(SHOTS, { recursive: true })
    browser = await getBrowser()
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('Shared browser has no context or already has three tabs')
    page = await context.newPage()
    page.setDefaultTimeout(5000)
    await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: PAGE }))
    const open = async (listing, [width, height] = [1280, 900]) => {
      await page.setViewportSize({ width, height })
      await page.goto('http://fixture.invalid/')
      await page.addStyleTag({ content: css })
      await page.evaluate(listing => { window.preset = listing }, listing)
      await page.addScriptTag({ content: code.replace('w.listing = [];', 'w.listing = w.preset;') })
      await page.locator('.live-held-chip').click()
      await page.locator('.live-held-sheet').waitFor()
    }
    const setListing = listing => page.evaluate(async listing => { window.listing = listing; await window.refresh() }, listing)
    const calls = () => page.evaluate(() => window.calls)
    const armedKeys = () => page.locator('[data-armed="true"]').count()

    // 1. A refresh that changes the list disarms the armed button; one tap then only arms, and posts nothing.
    await open(two)
    await page.getByRole('button', { name: 'Remove note 1' }).first().click()
    check('a first tap arms the note', await armedKeys() === 1)
    await setListing([two[0], topic('T2', 'Blog ideas', [...two[1].notes, note('Second blog note.', 4)])])
    await page.locator('.live-held-sheet li').nth(3).waitFor()  // React has drawn the new list.
    check('a list change after a refresh disarms', await armedKeys() === 0)
    await page.getByRole('button', { name: 'Remove note 1' }).first().click()
    check('one tap after a refresh posts nothing', (await calls()).length === 0, JSON.stringify(await calls()))

    // 2. A 409 disarms too: the store refused, the list moved, and a single tap must not delete.
    await open(two)
    await page.evaluate(changed => { window.onDrop = () => { window.listing = changed; throw new Error('Those notes changed. Look at the list again.') } },
      [topic('T1', 'Urgent Call Spec', [note('Ring for 45 seconds.', 5), two[0].notes[1]]), two[1]])
    await page.getByRole('button', { name: 'Remove note 1' }).first().click()
    await page.getByRole('button', { name: 'Confirm: remove note 1' }).click()
    await page.locator('.live-held-problem').waitFor()
    check('a 409 shows the store message', (await page.locator('.live-held-problem').textContent()).includes('Those notes changed'))
    check('the drop body includes the note number, id, and text', JSON.stringify((await calls())[0]?.[1]) === JSON.stringify({ id: 'T1', note: 1, note_id: 'N1', text: 'Ring for 30 seconds.' }), JSON.stringify(await calls()))
    check('a 409 leaves nothing armed', await armedKeys() === 0)
    await page.getByRole('button', { name: 'Remove note 1' }).first().click()
    check('one tap after a 409 posts nothing', (await calls()).length === 1, JSON.stringify(await calls()))

    // 2b. A failure that leaves the list as it was (a 500, a timeout) disarms as well.
    await open(two)
    await page.evaluate(() => { window.onDrop = () => { throw new Error('Tether took too long to answer.') } })
    await page.getByRole('button', { name: 'Clear topic' }).first().click()
    await page.getByRole('button', { name: 'Tap again to clear 2 notes' }).click()
    await page.locator('.live-held-problem').waitFor()
    check('a failure with the same list leaves nothing armed', await armedKeys() === 0)
    check('focus returns to the tapped button', await page.evaluate(() => document.activeElement?.textContent) === 'Clear topic')

    // 2c. A failed delete that empties the list closes the sheet; the old alert does not come back with a new note.
    await open([two[1]])
    await page.evaluate(() => { window.onDrop = () => { window.listing = []; throw new Error('Those notes changed. Look at the list again.') } })
    await page.getByRole('button', { name: 'Remove note 1' }).click()
    await page.getByRole('button', { name: 'Confirm: remove note 1' }).click()
    await page.locator('.live-held-chip').waitFor({ state: 'detached' })
    await setListing([topic('T9', 'New topic', [note('Fresh note.', 9)])])
    await page.locator('.live-held-chip').click()
    await page.locator('.live-held-sheet li').first().waitFor()
    check('a reopened sheet shows no old alert', await page.locator('.live-held-problem').count() === 0)

    for (const size of [[320, 640], [1280, 900]]) {
      const width = size[0]
      for (const [listing, number] of [[twins, 2], [apart, 3]]) {
        await open(listing, size)
        await page.getByRole('button', { name: `Remove note ${number}`, exact: true }).click()
        const confirm = page.getByRole('button', { name: `Confirm: remove note ${number}`, exact: true })
        check(`only twin note ${number} is armed at ${width}`,
          await armedKeys() === 1 && await confirm.getAttribute('data-armed') === 'true')
        await confirm.click()
        const posted = await calls()
        check(`twin note ${number} posts its own number and id at ${width}`, JSON.stringify(posted) === JSON.stringify([
          ['friday-notes/drop', { id: 'T1', note: number, note_id: listing[0].notes[number - 1].id, text: 'Ring twice.' }],
        ]), JSON.stringify(posted))
      }

      const pair = topic('T1', 'Urgent Call Spec', exactTwins.slice(0, 2))
      await open([pair], size)
      await page.getByRole('button', { name: 'Remove note 2', exact: true }).click()
      const armedTwin = page.getByRole('button', { name: 'Confirm: remove note 2', exact: true })
      await armedTwin.evaluate(button => { window.armedTwin = button })
      await setListing([{ ...pair, notes: pair.notes.slice(1) }])
      await page.locator('.live-held-remove').nth(1).waitFor({ state: 'detached' })
      const survivor = page.getByRole('button', { name: 'Remove note 1', exact: true })
      check(`another client removing the first twin keeps focus on the same second twin at ${width}`,
        await survivor.evaluate(button => button === window.armedTwin && document.activeElement === button
          && button.dataset.key === 'T1\nN2'))
      check(`the changed list requires a new confirmation at ${width}`, await armedKeys() === 0 && (await calls()).length === 0)
      await page.screenshot({ path: path.join(SHOTS, `surviving-twin-${width}.png`) })
      await survivor.click()
      await page.getByRole('button', { name: 'Confirm: remove note 1', exact: true }).click()
      await page.locator('.live-held-chip').waitFor({ state: 'detached' })
      check(`dropping the survivor posts its new number with the same id at ${width}`,
        JSON.stringify((await calls())[0]?.[1]) === JSON.stringify({ id: 'T1', note: 1, note_id: 'N2', text: 'Twin' }), JSON.stringify(await calls()))

      await open(twins, size)
      await page.evaluate(() => { window.onDrop = () => { throw new Error('Those notes changed. Look at the list again.') } })
      await page.getByRole('button', { name: 'Remove note 2', exact: true }).click()
      await page.getByRole('button', { name: 'Confirm: remove note 2', exact: true }).click()
      await page.getByRole('alert').waitFor()
      await page.locator('.live-held-remove:not(:disabled)').first().waitFor()
      const failedFocus = await page.evaluate(() => document.activeElement?.getAttribute('aria-label'))
      check(`a 409 returns focus to twin note 2 at ${width}`, failedFocus === 'Remove note 2', failedFocus)

      await open(shiftedTwins, size)
      await page.evaluate(listing => { window.onDrop = () => { window.listing = listing; throw new Error('Those notes changed. Look at the list again.') } },
        [topic('T1', 'Urgent Call Spec', shiftedTwins[0].notes.slice(1))])
      await page.getByRole('button', { name: 'Remove note 3', exact: true }).click()
      await page.getByRole('button', { name: 'Confirm: remove note 3', exact: true }).click()
      await page.getByRole('alert').waitFor()
      await page.locator('.live-held-remove').nth(3).waitFor({ state: 'detached' })
      await page.locator('.live-held-remove:not(:disabled)').first().waitFor()
      const shiftedFocus = await page.evaluate(() => document.activeElement?.getAttribute('aria-label'))
      check(`a 409 focuses the twin after its position changes at ${width}`, shiftedFocus === 'Remove note 2', shiftedFocus)
      await page.screenshot({ path: path.join(SHOTS, `shifted-twin-focus-${width}.png`) })

      await open(twins, size)
      const remaining = [topic('T1', 'Urgent Call Spec', twins[0].notes.slice(1))]
      await page.evaluate(listing => { window.onDrop = () => { window.listing = listing; return { ok: true } } }, remaining)
      await page.getByRole('button', { name: 'Remove note 1', exact: true }).click()
      await page.getByRole('button', { name: 'Confirm: remove note 1', exact: true }).click()
      await page.locator('.live-held-remove').nth(2).waitFor({ state: 'detached' })
      await page.locator('.live-held-remove:not(:disabled)').first().waitFor()
      const successFocus = await page.evaluate(() => document.activeElement?.getAttribute('aria-label'))
      check(`a successful removal focuses the remaining twin at ${width}`, successFocus === 'Remove note 1', successFocus)

      await open(shiftedTwins, size)
      await page.evaluate(listing => { window.onDrop = () => { window.listing = listing; return { ok: true } } },
        [topic('T1', 'Urgent Call Spec', shiftedTwins[0].notes.slice(2))])
      await page.getByRole('button', { name: 'Remove note 2', exact: true }).click()
      await page.getByRole('button', { name: 'Confirm: remove note 2', exact: true }).click()
      await page.locator('.live-held-remove').nth(2).waitFor({ state: 'detached' })
      await page.locator('.live-held-remove:not(:disabled)').first().waitFor()
      const shiftedNextFocus = await page.evaluate(() => document.activeElement?.getAttribute('aria-label'))
      check(`a successful removal focuses the next twin after its position changes at ${width}`,
        shiftedNextFocus === 'Remove note 1', shiftedNextFocus)

      for (const { name, removed, tapped, refused, failListing = false, label, text, notes = threeTwins, shot } of [
        { name: 'a 409 follows the tapped middle twin when the first twin is gone',
          removed: [0], tapped: 3, refused: true, label: 'Remove note 2', text: 'Twin' },
        { name: 'a 409 focuses After when the tapped middle twin is gone',
          removed: [2], tapped: 3, refused: true, label: 'Remove note 3', text: 'After' },
        { name: 'a successful removal follows the next twin when the first twin is also gone',
          removed: [0, 1], tapped: 2, refused: false, label: 'Remove note 1', text: 'Twin' },
        { name: 'a successful removal of the first of three twins focuses the new first twin',
          notes: exactTwins, removed: [0], tapped: 1, refused: false, label: 'Remove note 1', text: 'Twin', shot: 'three-twins-first' },
        { name: 'a successful removal of the middle twin focuses the twin after it',
          notes: exactTwins, removed: [1], tapped: 2, refused: false, label: 'Remove note 2', text: 'Twin' },
        { name: 'a successful removal of the last twin focuses the twin before it',
          notes: exactTwins, removed: [2], tapped: 3, refused: false, label: 'Remove note 2', text: 'Twin' },
        { name: 'a 409 on the middle twin with no change keeps focus on it',
          notes: exactTwins, removed: [], tapped: 2, refused: true, label: 'Remove note 2', text: 'Twin' },
        { name: 'a successful removal of note 1 whose refresh fails focuses note 2',
          notes: distinct, removed: [0], tapped: 1, failListing: true, label: 'Remove note 2', text: 'B', shot: 'refresh-fails-first' },
        { name: 'a successful removal of note 2 whose refresh fails focuses note 3',
          notes: distinct, removed: [1], tapped: 2, failListing: true, label: 'Remove note 3', text: 'C' },
        { name: 'a successful removal of note 3 whose refresh fails focuses note 2',
          notes: distinct, removed: [2], tapped: 3, failListing: true, label: 'Remove note 2', text: 'B' },
      ]) {
        await open([topic('T1', 'Urgent Call Spec', notes)], size)
        const remaining = notes.filter((_, index) => !removed.includes(index))
        await page.evaluate(({ listing, refused, failListing }) => {
          window.onDrop = () => {
            window.listing = listing
            if (refused) throw new Error('Those notes changed. Look at the list again.')
            window.failListing = failListing
            return { ok: true }
          }
        }, { listing: [topic('T1', 'Urgent Call Spec', remaining)], refused, failListing })
        await page.getByRole('button', { name: `Remove note ${tapped}`, exact: true }).click()
        await page.getByRole('button', { name: `Confirm: remove note ${tapped}`, exact: true }).click()
        if (refused) await page.getByRole('alert').waitFor()
        const enabledRemove = page.locator('.live-held-remove:not(:disabled)')
        if (failListing) {
          await page.getByRole('button', { name: `Remove note ${tapped}`, exact: true }).and(enabledRemove).waitFor()
        } else {
          await page.locator('.live-held-remove').nth(remaining.length).waitFor({ state: 'detached' })
          await enabledRemove.first().waitFor()
        }
        const focused = await page.evaluate(() => ({
          label: document.activeElement?.getAttribute('aria-label'),
          text: document.activeElement?.closest('li')?.querySelector('span')?.textContent,
        }))
        check(`${name} at ${width}`, focused.label === label && focused.text === text, JSON.stringify(focused))
        if (failListing) {
          const noteCount = await page.locator('.live-held-sheet li').count()
          const alertCount = await page.getByRole('alert').count()
          check(`failed refresh after removing note ${tapped} keeps 3 notes and shows no alert at ${width}`,
            noteCount === 3 && alertCount === 0, JSON.stringify({ noteCount, alertCount }))
          await page.evaluate(() => { window.failListing = false })
        }
        if (shot) await page.screenshot({ path: path.join(SHOTS, `${shot}-${width}.png`) })
      }
    }

    // Focus follows a surviving note through a refresh by its stable key.
    {
      const A = note('A', 1), B = note('B', 2), C = note('C', 3)
      const D = note('B', 2, 1), E = note('C', 3, 1), T = note('Twin', 1)
      const U = note('U', 2, 1), T2 = note('Twin', 3, 1), T3 = note('Twin', 4, 1)
      const X = note('X', 5, 3), Z = note('Z', 9), Y = note('Y', 10), W = note('W', 11)
      const t1 = notes => topic('T1', 'Urgent Call Spec', notes)
      const t2 = topic('T2', 'Blog ideas', [Z])
      const t2zy = topic('T2', 'Blog ideas', [Z, Y])
      const t2y = topic('T2', 'Blog ideas', [Y])
      const t3w = topic('T3', 'Garden plan', [W])
      const drops = [
        { name: 'focus follows B after dropping A', notes: [A, B, C], tapped: 1, next: 'B', label: 'Remove note 1' },
        { name: 'focus follows C after dropping B', notes: [A, B, C], tapped: 2, next: 'C', label: 'Remove note 2' },
        { name: 'focus follows B after dropping the first note with a shared timestamp',
          notes: [A, D, E], tapped: 1, next: 'B', label: 'Remove note 1' },
        { name: 'focus follows C after dropping the middle note with a shared timestamp',
          notes: [A, D, E], tapped: 2, next: 'C' },
        { name: 'focus follows B after dropping the last note with a shared timestamp',
          notes: [A, D, E], tapped: 3, next: 'B' },
        { name: 'focus follows the second of two twins after dropping the first', notes: [T, T2], tapped: 1, next: 'Twin', shot: true },
        { name: 'focus follows the first of two twins after dropping the second', notes: [T, T2], tapped: 2, next: 'Twin' },
        { name: 'focus follows a surviving twin after dropping the middle of three twins', notes: [T, T2, T3], tapped: 2, next: 'Twin' },
        { name: 'focus follows U after dropping the twin before it', notes: [T, U, T2], tapped: 1, next: 'U', label: 'Remove note 1' },
        { name: 'focus moves to the next twin after dropping U', notes: [T, U, T2], tapped: 2, next: 'Twin' },
        { name: 'focus follows the second twin before X after dropping the first', notes: [T, T2, X], tapped: 1, next: 'Twin' },
      ]
      const lists = [
        { name: 'focus follows note C when note A goes (no drop)',
          notes: [A, B, C], focused: 3, updates: [[B, C]], next: 'C', label: 'Remove note 2' },
        { name: 'focus follows X when a twin before it goes (no drop)',
          notes: [T, T2, X], focused: 3, updates: [[T2, X]], next: 'X' },
        { name: 'focus follows U when the twin before it goes (no drop)',
          notes: [T, U, T2], focused: 2, updates: [[U, T2]], next: 'U', label: 'Remove note 1' },
        { name: 'focus stays on B through fresh, old and fresh lists (no drop)',
          notes: [A, B, C], focused: 2, updates: [[B, C], [A, B, C], [B, C]], next: 'B' },
        { name: 'focus follows the second twin when the first goes (no drop)',
          notes: [T, T2, X], focused: 2, updates: [[T2, X]], next: 'Twin', label: 'Remove note 1' },
        { name: 'focus stays on Close when the previously focused note moves (no drop)',
          notes: [A, B, C], focused: 3, control: 'close', updates: [[B, C]], next: 'close' },
        { name: 'focus stays on Clear topic when the previously focused note goes (no drop)',
          notes: [A, B, C], focused: 3, control: 'clear', updates: [[B]], next: 'clear' },
        { name: 'focus stays on the chip after Escape and a refresh (no drop)',
          notes: [A, B, C], focused: 3, control: 'chip', updates: [[B]], next: 'chip' },
        { name: 'focus moves to the sheet when the focused topic goes (no drop)',
          notes: [A, B, C], focused: 3, otherTopic: true, updates: [null], next: 'sheet' },
        { name: 'focus follows C after a refresh shows it while B keeps focus',
          notes: [A, B], focused: 2, updates: [[A, B, C], [A, C]], during: ['B'], next: 'C' },
        { name: 'focus follows B after a refresh shows it while A keeps focus',
          notes: [A], focused: 1, updates: [[A, B], [B]], during: ['A'], next: 'B' },
        { name: 'focus follows C when A and B go after the user sees C',
          notes: [A, B], focused: 1, updates: [[A, B, C], [C]], during: ['A'], next: 'C' },
        { name: 'focus falls back to A when the refresh that removes B first shows C',
          notes: [A, B], focused: 2, updates: [[A, C]], next: 'A' },
      ]
      const focusChanges = [
        { name: 'focus that left the widget stays out after a refresh (blur)',
          notes: [A, B, C], actions: [['focus', 3], ['blur'], ['list', [A, B, C]], ['list', [B, C]]],
          expected: ['C', 'BODY', 'BODY', 'BODY'] },
        { name: 'focus that left the widget stays out after a refresh (outside then blur)',
          notes: [A, B, C], actions: [['focus', 3], ['outside'], ['blur'], ['list', [A, B, C]], ['list', [B, C]]],
          expected: ['C', 'outside', 'BODY', 'BODY', 'BODY'] },
        { name: 'focus stays on the outside control after a refresh',
          notes: [A, B, C], actions: [['focus', 3], ['outside'], ['list', [B, C]]],
          expected: ['C', 'outside', 'outside'] },
        { name: 'focus that left the widget stays out after a refresh (drop)',
          notes: [A, B, C], actions: [['drop', 1], ['blur'], ['list', [B, C]]], expected: ['B', 'BODY', 'BODY'] },
        { name: 'focus that left the widget stays out after a refresh (twin drop)',
          notes: [T, T2, X], actions: [['drop', 1], ['blur'], ['list', [T2, X]]], expected: ['Twin', 'BODY', 'BODY'] },
        { name: 'focus follows the note after focus returns to the widget',
          notes: [A, B, C], actions: [['focus', 3], ['blur'], ['focus', 2], ['list', [B, C]]],
          expected: ['C', 'BODY', 'B', 'B'], label: 'Remove note 1' },
      ]
      const t2z = t2
      const draft = { state: 'ready', error: null, chat: null, asked_close: false,
        revisions: [{ rev: 1, text: 'Version 1.', skill: null, summary: 'S.', at: now }] }
      const d1 = notes => ({ ...t1(notes), draft })
      const d2z = { ...t2z, draft }
      const inFlight = [
        { name: 'a drop with no focus move in flight focuses the next note',
          start: [t1([A, B, C])], tapped: 1, rest: [t1([B, C])], expected: ['BODY', 'B'] },
        { name: 'focus moved to an outside control in flight stays there after the drop',
          start: [t1([A, B, C])], tapped: 1, moves: ['other'], rest: [t1([B, C])], expected: ['BODY', 'other', 'other'] },
        { name: 'a blur in flight changes nothing, so the drop focuses the next note',
          start: [t1([A, B, C])], tapped: 1, moves: ['blur'], rest: [t1([B, C])], expected: ['BODY', 'BODY', 'B'] },
        { name: 'focus that left the widget in flight stays out after the drop',
          start: [t1([A, B, C])], tapped: 1, moves: ['other', 'blur'], rest: [t1([B, C])],
          expected: ['BODY', 'other', 'BODY', 'BODY'] },
        { name: 'focus moved by Tab in flight stays on Close after the drop',
          start: [t1([A, B, C])], tapped: 1, moves: ['tab'], rest: [t1([B, C])], expected: ['BODY', 'close', 'close'] },
        { name: 'a twin drop with no focus move in flight focuses the other twin',
          start: [t1([T, T2, X])], tapped: 1, rest: [t1([T2, X])], expected: ['BODY', 'Twin'] },
        { name: 'focus moved to an outside control in flight stays there after a twin drop',
          start: [t1([T, T2, X])], tapped: 1, moves: ['other'], rest: [t1([T2, X])], expected: ['BODY', 'other', 'other'] },
        { name: 'dropping the last note with no focus move in flight focuses Talk',
          start: [t1([A])], tapped: 1, rest: [], expected: ['BODY', 'outside'] },
        { name: 'focus moved to an outside control in flight stays there after the last note goes',
          start: [t1([A])], tapped: 1, moves: ['other'], rest: [], expected: ['BODY', 'other', 'other'] },
        { name: 'a failed drop with no focus move in flight focuses the tapped note',
          start: [t1([A, B, C])], tapped: 1, fail: true, rest: [t1([A, B, C])], expected: ['BODY', 'A'],
          label: 'Remove note 1', alert: 'Tether took too long to answer.' },
        { name: 'focus moved to an outside control in flight stays there after a failed drop',
          start: [t1([A, B, C])], tapped: 1, moves: ['other'], fail: true, rest: [t1([A, B, C])],
          expected: ['BODY', 'other', 'other'] },
        { name: 'a topic clear with no focus move in flight focuses the next topic',
          start: [t1([A, B]), t2z], tapped: 'clear', rest: [t2z], expected: ['BODY', 'Z'] },
        { name: 'focus moved to an outside control in flight stays there after a topic clear',
          start: [t1([A, B]), t2z], tapped: 'clear', moves: ['other'], rest: [t2z], expected: ['BODY', 'other', 'other'] },
        // Focus moves in flight onto an element the drop removes: the draft of the cleared topic, or Close with the last note.
        { name: 'a topic clear focuses the next topic when focus moved in flight to the draft it removes',
          start: [d1([A, B]), t2z], tapped: 'clear', moves: ['draft'], rest: [t2z], expected: ['BODY', 'draft T1', 'Z'] },
        { name: 'a topic clear focuses the next topic when Tab moved focus in flight to the draft it removes',
          start: [d1([A, B]), t2z], tapped: 'clear', moves: ['tab', 'tab'], rest: [t2z], expected: ['BODY', 'close', 'draft T1', 'Z'] },
        { name: 'focus that left the removed draft in flight stays out after a topic clear',
          start: [d1([A, B]), t2z], tapped: 'clear', moves: ['draft', 'blur'], rest: [t2z], expected: ['BODY', 'draft T1', 'BODY', 'BODY'] },
        { name: 'focus moved in flight to a draft that stays keeps it after the drop',
          start: [d1([A, B, C])], tapped: 1, moves: ['draft'], rest: [d1([B, C])], expected: ['BODY', 'draft T1', 'draft T1'] },
        { name: 'focus moved in flight to the other topic draft keeps it after the drop',
          start: [t1([A, B, C]), d2z], tapped: 1, moves: ['draft'], rest: [t1([B, C]), d2z], expected: ['BODY', 'draft T2', 'draft T2'] },
        { name: 'dropping the last note focuses Talk when Tab moved focus in flight to Close',
          start: [t1([A])], tapped: 1, moves: ['tab'], rest: [], expected: ['BODY', 'close', 'outside'] },
        { name: 'focus that left Close in flight stays out after the last note goes',
          start: [t1([A])], tapped: 1, moves: ['tab', 'blur'], rest: [], expected: ['BODY', 'close', 'BODY', 'BODY'] },
        { name: 'focus moved from an outside control back to Close in flight stays on Close after the drop',
          start: [t1([A, B, C])], tapped: 1, moves: ['other', 'tab'], rest: [t1([B, C])], expected: ['BODY', 'other', 'close', 'close'] },
        { name: 'dropping B focuses C when a refresh shows C in flight',
          start: [t1([A, B])], tapped: 2, moves: [['list', [t1([A, B, C])]]], rest: [t1([A, C])], expected: ['BODY', 'BODY', 'C'] },
        { name: 'dropping A focuses B when a refresh shows B in flight',
          start: [t1([A])], tapped: 1, moves: [['list', [t1([A, B])]]], rest: [t1([B])], expected: ['BODY', 'BODY', 'B'] },
        { name: 'dropping B focuses A when only the drop refresh shows C',
          start: [t1([A, B])], tapped: 2, rest: [t1([A, C])], expected: ['BODY', 'A'] },
        { name: 'dropping a twin focuses the survivor when the drop already appears in flight',
          start: [t1([T, T2])], tapped: 1, moves: [['list', [t1([T2])]]], rest: [t1([T2])], expected: ['BODY', 'BODY', 'Twin'] },
        { name: 'clearing a topic focuses Y when Z goes in flight',
          start: [t1([A, B]), t2zy], tapped: 'clear', moves: [['list', [t1([A, B]), t2y]]], rest: [t2y], expected: ['BODY', 'BODY', 'Y'] },
        { name: 'clearing a topic focuses Y when Z goes in the drop refresh',
          start: [t1([A, B]), t2zy], tapped: 'clear', rest: [t2y], expected: ['BODY', 'Y'] },
        { name: 'clearing a topic focuses Z when it stays the next topic’s first note',
          start: [t1([A, B]), t2zy], tapped: 'clear', rest: [t2zy], expected: ['BODY', 'Z'] },
        { name: 'clearing a topic focuses Z when T2 shows in flight',
          start: [t1([A, B])], tapped: 'clear', moves: [['list', [t1([A, B]), t2]]], rest: [t2], expected: ['BODY', 'BODY', 'Z'] },
        { name: 'dropping the only note focuses Z when T2 shows in flight',
          start: [t1([A])], tapped: 1, moves: [['list', [t1([A]), t2]]], rest: [t2], expected: ['BODY', 'BODY', 'Z'] },
        { name: 'clearing a topic focuses W when T3 replaces T2 in flight',
          start: [t1([A, B]), t2], tapped: 'clear', moves: [['list', [t1([A, B]), t3w]]], rest: [t3w], expected: ['BODY', 'BODY', 'W'] },
        { name: 'dropping the only note focuses W when T3 replaces T2 in flight',
          start: [t1([A]), t2], tapped: 1, moves: [['list', [t1([A]), t3w]]], rest: [t3w], expected: ['BODY', 'BODY', 'W'] },
        { name: 'clearing a topic focuses W when T3 shows before it in flight',
          start: [t1([A, B])], tapped: 'clear', moves: [['list', [t3w, t1([A, B])]]], rest: [t3w], expected: ['BODY', 'BODY', 'W'] },
        { name: 'clearing a topic focuses Z, the later topic, when T3 shows before it in flight',
          start: [t1([A, B]), t2], tapped: 'clear', moves: [['list', [t3w, t1([A, B]), t2]]], rest: [t3w, t2],
          expected: ['BODY', 'BODY', 'Z'] },
        { name: 'clearing a topic keeps the old order when another client removes it in flight',
          start: [t1([A, B]), t2], tapped: 'clear', moves: [['list', [t3w, t2]]], rest: [t3w, t2], expected: ['BODY', 'BODY', 'Z'] },
        // A topic the user saw stays a fallback after it leaves a list in flight, as a note stays in `before`.
        { name: 'clearing a topic focuses Z when T2 leaves in flight and is back in the answer',
          start: [t1([A, B]), t2], tapped: 'clear', moves: [['list', [t1([A, B])]]], rest: [t2], expected: ['BODY', 'BODY', 'Z'] },
        { name: 'dropping the only note focuses Z when T2 leaves in flight and is back in the answer',
          start: [t1([A]), t2], tapped: 1, moves: [['list', [t1([A])]]], rest: [t2], expected: ['BODY', 'BODY', 'Z'] },
        { name: 'clearing a topic focuses Z when the second of two lists in flight drops T2',
          start: [t1([A, B]), t2], tapped: 'clear', moves: [['list', [t1([A, B]), t2]], ['list', [t1([A, B])]]], rest: [t2],
          expected: ['BODY', 'BODY', 'BODY', 'Z'] },
        { name: 'clearing a topic focuses W from the last list before T2 that left in flight',
          start: [t1([A, B]), t2], tapped: 'clear', moves: [['list', [t1([A, B]), t3w]]], rest: [t2, t3w], expected: ['BODY', 'BODY', 'W'] },
        { name: 'control: dropping B focuses C when C leaves in flight and is back in the answer',
          start: [t1([A, B, C])], tapped: 2, moves: [['list', [t1([A, B])]]], rest: [t1([A, C])], expected: ['BODY', 'BODY', 'C'] },
        { name: 'control: clearing a topic focuses Z when T3 shows in flight and goes before the answer',
          start: [t1([A, B]), t2], tapped: 'clear', moves: [['list', [t1([A, B]), t3w, t2]]], rest: [t2], expected: ['BODY', 'BODY', 'Z'] },
        { name: 'control: a failed clear keeps focus on its Clear topic when T3 shows in flight',
          start: [t1([A, B])], tapped: 'clear', moves: [['list', [t1([A, B]), t3w]]], fail: true, rest: [t1([A, B]), t3w],
          expected: ['BODY', 'BODY', 'clear'], label: 'Urgent Call Spec', alert: 'Tether took too long to answer.' },
        { name: 'control: clearing a topic focuses the sheet when T3 shows only in the drop refresh',
          start: [t1([A, B])], tapped: 'clear', rest: [t3w], expected: ['BODY', 'sheet'] },
        { name: 'control: clearing a topic focuses the sheet when a refresh during the drop refresh ends it with the unseen T3',
          start: [t1([A, B])], tapped: 'clear', wait: [['list', [t3w]]], rest: [t3w], expected: ['BODY', 'sheet', 'sheet'] },
        // B520: overlapping refreshes share one read, and the newest answer ends them all. A refresh during the drop
        // refresh therefore ends the drop refresh with its list, and the drop plan applies at once (step 2). A note that
        // first shows in that list was never on screen before the plan, so it does not get focus (decision 11).
        { name: 'dropping B focuses A when a refresh during the drop refresh ends it with the unseen C',
          start: [t1([A, B])], tapped: 2, wait: [['list', [t1([A, C])]]], rest: [t1([A, C])], expected: ['BODY', 'A', 'A'],
          label: 'Remove note 1' },
        { name: 'dropping A focuses Clear topic when a refresh during the drop refresh ends it with the unseen B',
          start: [t1([A])], tapped: 1, wait: [['list', [t1([B])]]], rest: [t1([B])], expected: ['BODY', 'clear', 'clear'] },
        { name: 'dropping twin 2 focuses the other twin when a refresh during the drop refresh ends it with the unseen X',
          start: [t1([T, T2])], tapped: 2, wait: [['list', [t1([T, X])]]], rest: [t1([T, X])], expected: ['BODY', 'Twin', 'Twin'],
          label: 'Remove note 1' },
        { name: 'clearing a topic focuses Y when a refresh during the drop refresh ends it without Z',
          start: [t1([A, B]), t2zy], tapped: 'clear', wait: [['list', [t2y]]], rest: [t2y], expected: ['BODY', 'Y', 'Y'],
          label: 'Remove note 1' },
        { name: 'control: dropping B focuses A when only the held drop refresh shows C',
          start: [t1([A, B])], tapped: 2, wait: [], rest: [t1([A, C])], expected: ['BODY', 'A'] },
        { name: 'control: a failed drop keeps focus on B when a refresh during the drop refresh shows C',
          start: [t1([A, B])], tapped: 2, wait: [['list', [t1([A, B, C])]]], fail: true, rest: [t1([A, B, C])],
          expected: ['BODY', 'B', 'B'], label: 'Remove note 2' },
        { name: 'focus moved during the drop refresh stays on the outside control',
          start: [t1([A, B, C])], tapped: 1, wait: ['other'], rest: [t1([B, C])], expected: ['BODY', 'other', 'other'] },
        // Round 9: `late` is a list from a read sent before the drop answered. Its answer comes just before the drop's,
        // so React commits it after the drop settled and its own refresh started. The user sees it: it counts.
        { name: 'clearing a topic focuses Z when an earlier refresh shows T2 just before the drop answers',
          start: [t1([A, B])], tapped: 'clear', late: [t1([A, B]), t2], rest: [t2], expected: ['BODY', 'BODY', 'Z'] },
        { name: 'dropping B focuses C when an earlier refresh shows C just before the drop answers',
          start: [t1([A, B])], tapped: 2, late: [t1([A, B, C])], rest: [t1([A, C])], expected: ['BODY', 'BODY', 'C'] },
        { name: 'dropping the only note focuses Z when an earlier refresh shows T2 just before the drop answers',
          start: [t1([A])], tapped: 1, late: [t1([A]), t2], rest: [t2], expected: ['BODY', 'BODY', 'Z'] },
        { name: 'dropping the only note focuses B when an earlier refresh shows B just before the drop answers',
          start: [t1([A])], tapped: 1, late: [t1([A, B])], rest: [t1([B])], expected: ['BODY', 'BODY', 'B'] },
        { name: 'control: dropping B focuses A when a refresh during the drop refresh ends it with the unseen C after a late T2',
          start: [t1([A, B])], tapped: 2, late: [t1([A, B]), t2], wait: [['list', [t1([A, C]), t2]]], rest: [t1([A, C]), t2],
          expected: ['BODY', 'BODY', 'A', 'A'], label: 'Remove note 1' },
        { name: 'control: a failed drop keeps focus on B when an earlier refresh shows C just before the drop answers',
          start: [t1([A, B])], tapped: 2, late: [t1([A, B, C])], fail: true, rest: [t1([A, B, C])],
          expected: ['BODY', 'BODY', 'B'], label: 'Remove note 2' },
        // The late list and the end of the drop commit in one render: the list counts all the same.
        { name: 'dropping B focuses C when a late list shows C and the drop refresh fails',
          start: [t1([A, B])], tapped: 2, late: [t1([A, B, C])], lateFails: true, rest: [t1([A, B, C])], expected: ['BODY', 'C', 'C'] },
        // `stale`: an earlier read is still out when the drop answers. The drop refresh joins its batch (B520), so its
        // answer never shows and never counts.
        { name: 'control: dropping B focuses A when the drop refresh supersedes an earlier read that would show C',
          start: [t1([A, B])], tapped: 2, stale: [t1([A, B, C])], rest: [t1([A, C])], expected: ['BODY', 'A', 'A'],
          label: 'Remove note 1' },
        // Round 10: `settle` moves focus in the task in which the drop refresh answers, after the drop ends and before
        // React renders the plan. A move then is a move during the drop: it stays where it went.
        { name: 'focus moved to Close after the drop refresh answers stays on Close',
          start: [t1([A, B, C])], tapped: 1, settle: '.live-held-x', rest: [t1([B, C])], expected: ['BODY', 'close'] },
        { name: 'focus moved to an outside control after the clear refresh answers stays there',
          start: [t1([A, B]), t2z], tapped: 'clear', settle: '#other', rest: [t2z], expected: ['BODY', 'other'] },
        { name: 'focus moved to an outside control after the only-note refresh answers stays there',
          start: [t1([A])], tapped: 1, settle: '#other', rest: [], expected: ['BODY', 'other'] },
        { name: 'focus moved to an outside control after a failed drop and its refresh stays there',
          start: [t1([A, B, C])], tapped: 1, fail: true, settle: '#other', rest: [t1([A, B, C])], expected: ['BODY', 'other'] },
        { name: 'focus moved to an outside control after the drop refresh fails stays there',
          start: [t1([A, B, C])], tapped: 1, settle: '#other', settleFails: true, rest: [t1([A, B, C])], expected: ['BODY', 'other'] },
        { name: 'focus moved to a draft that stays after the drop refresh answers keeps it',
          start: [d1([A, B, C])], tapped: 1, settle: '.live-held-draft-text', rest: [d1([B, C])], expected: ['BODY', 'draft T1'] },
        { name: 'control: dropping the last note focuses Talk when focus moved to Close after the drop refresh answers',
          start: [t1([A])], tapped: 1, settle: '.live-held-x', rest: [], expected: ['BODY', 'outside'] },
      ]
      const focus = () => page.evaluate(() => {
        const at = document.activeElement
        if (!at || at === document.body) return { name: 'BODY' }
        if (at.matches('.live-held-remove')) {
          return { name: at.closest('li').querySelector('span').textContent, label: at.getAttribute('aria-label') }
        }
        if (at.matches('.live-held-x')) return { name: 'close' }
        if (at.matches('.live-held-clear')) return { name: 'clear', label: at.closest('section')?.getAttribute('aria-label') }
        if (at.matches('.live-held-chip')) return { name: 'chip' }
        if (at.matches('.live-held-sheet')) return { name: 'sheet' }
        if (at.matches('.live-held-draft-text')) return { name: `draft ${at.closest('[data-draft]').dataset.draft}` }
        if (at.matches('#talk')) return { name: 'outside' }
        if (at.matches('#other')) return { name: 'other' }
        return { name: at.tagName + '#' + at.id }
      })
      const frame = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => resolve())))
      const waitForNotes = notes => page.waitForFunction(texts => {
        const rows = [...document.querySelectorAll('.live-held-sheet li > span')]
        return rows.length === texts.length && rows.every((row, index) => row.textContent === texts[index])
      }, notes.map(note => note.text))
      const removeButton = number => page.getByRole('button', { name: `Remove note ${number}`, exact: true })
      const dropWithFailedListing = async (tapped, remaining) => {
        await page.evaluate(listing => {
          window.onDrop = () => {
            window.listing = listing
            window.failListing = true
            return { ok: true }
          }
        }, [t1(remaining)])
        await removeButton(tapped).click()
        await page.getByRole('button', { name: `Confirm: remove note ${tapped}`, exact: true }).click()
        await removeButton(tapped).and(page.locator('.live-held-remove:not(:disabled)')).waitFor()
        const stale = await focus()
        await page.evaluate(() => { window.failListing = false })
        return stale
      }
      const checkFocus = (name, width, steps, actual, expected, label) => {
        const matches = actual.length === expected.length && actual.every((at, index) => at.name === expected[index])
          && (!label || actual.at(-1).label === label)
        check(`${name} at ${width}`, matches, JSON.stringify({ steps, expected, label, actual }))
      }

      for (const size of [[1280, 900], [320, 640]]) {
        const width = size[0]
        for (const { name, notes, tapped, next, label, shot } of drops) {
          await open([t1(notes)], size)
          const remaining = notes.filter((_, index) => index !== tapped - 1)
          const stale = await dropWithFailedListing(tapped, remaining)
          await setListing([t1(remaining)])
          await page.waitForFunction(count => document.querySelectorAll('.live-held-sheet li').length === count, remaining.length)
          await frame()
          checkFocus(name, width, [`drop note ${tapped}, listing fails`, 'listing succeeds'],
            [stale, await focus()], [next, next], label)
          if (shot) await page.screenshot({ path: path.join(SHOTS, `refresh-twin-follow-${width}.png`) })
        }

        for (const { name, notes, focused, control, otherTopic, updates, during = [], next, label } of lists) {
          await open(otherTopic ? [t1(notes), t2] : [t1(notes)], size)
          await removeButton(focused).focus()
          const steps = [`focus note ${focused}`]
          const actual = [await focus()]
          const expected = [notes[focused - 1].text]
          if (control) {
            if (control === 'chip') {
              await page.keyboard.press('Escape')
              await page.locator('.live-held-sheet').waitFor({ state: 'detached' })
              steps.push('press Escape')
            } else {
              await page.getByRole('button', { name: control === 'close' ? 'Close held notes' : 'Clear topic', exact: true }).focus()
              steps.push(`focus ${control}`)
            }
            actual.push(await focus())
            expected.push(control)
          }
          for (const [index, update] of updates.entries()) {
            await setListing(update ? [t1(update)] : [t2])
            if (control !== 'chip') await waitForNotes(update ?? t2.notes)
            await frame()
            steps.push(update ? `list [${update.map(note => note.text).join(', ')}]` : 'list T2 only')
            actual.push(await focus())
            expected.push(during[index] ?? next)
          }
          checkFocus(name, width, steps, actual, expected, label)
        }

        for (const { name, notes, actions, expected, label } of focusChanges) {
          await open([t1(notes)], size)
          const steps = [], actual = []
          for (const [action, value] of actions) {
            switch (action) {
              case 'focus':
                await removeButton(value).focus()
                steps.push(`focus note ${value}`)
                break
              case 'blur':
                await page.evaluate(() => document.activeElement.blur())
                steps.push('blur')
                break
              case 'outside':
                await page.locator('#talk').focus()
                steps.push('focus outside (Talk)')
                break
              case 'drop':
                steps.push(`drop note ${value}, listing fails`)
                actual.push(await dropWithFailedListing(value, notes.filter((_, index) => index !== value - 1)))
                continue
              case 'list':
                await setListing([t1(value)])
                await page.waitForFunction(count => document.querySelectorAll('.live-held-sheet li').length === count, value.length)
                await frame()
                steps.push(`list [${value.map(note => note.text).join(', ')}]`)
                break
            }
            actual.push(await focus())
          }
          checkFocus(name, width, steps, actual, expected, label)
        }

        for (const { name, start, tapped, moves = [], late, lateFails = false, stale, wait, settle, settleFails = false, fail = false, rest, expected, label, alert } of inFlight) {
          await open(start, size)
          await page.evaluate(rest => {
            window.onDrop = () => new Promise((resolve, reject) => {
              window.release = fail => {
                window.listing = rest
                if (fail) reject(new Error('Tether took too long to answer.'))
                else resolve({ ok: true })
              }
            })
          }, rest)
          if (tapped === 'clear') {
            await page.getByRole('button', { name: 'Clear topic', exact: true }).first().click()
            await page.locator('.live-held-clear[data-armed="true"]').click()
          } else {
            // Topic T1 comes first: with two topics there are two "Remove note 1" buttons.
            await removeButton(tapped).first().click()
            await page.getByRole('button', { name: `Confirm: remove note ${tapped}`, exact: true }).click()
          }
          await page.waitForFunction(() => typeof window.release === 'function' && document.querySelector('.live-held-remove:disabled'))
          await frame()
          const steps = [tapped === 'clear' ? 'confirm Clear topic and hold the response' : `confirm Remove note ${tapped} and hold the response`]
          const actual = [await focus()]
          const runMove = async move => {
            const [action, listing] = Array.isArray(move) ? move : [move]
            switch (action) {
              case 'other':
                await page.locator('#other').focus()
                break
              case 'blur':
                await page.evaluate(() => document.activeElement.blur())
                break
              case 'tab':
                await page.keyboard.press('Tab')
                break
              case 'draft':
                await page.locator('.live-held-draft-text').first().focus()
                break
              case 'list':
                await setListing(listing)
                await waitForNotes(listing.flatMap(topic => topic.notes))
                await frame()
                break
            }
            steps.push(action === 'list' ? `list ${JSON.stringify(listing)}` : action)
            actual.push(await focus())
          }

          for (const move of moves) await runMove(move)
          let settled
          if (late) {
            // One task: an earlier read answers, then the drop, and the drop's own refresh starts. React renders the
            // late list in a later task, after the drop settled.
            await page.evaluate(({ late, fail, lateFails }) => {
              window.listing = late
              return window.refresh().then(() => {
                if (lateFails) window.failListing = true
                else window.holdListing = true
                window.release(fail)
              })
            }, { late, fail, lateFails })
            await waitForNotes(late.flatMap(topic => topic.notes))
            await frame()
            steps.push(`late list ${JSON.stringify(late)}, then release the ${fail ? 'failed' : 'successful'} drop${lateFails ? ' and fail its refresh' : ''}`)
            actual.push(await focus())
            if (lateFails) await page.evaluate(() => { window.failListing = false })
          } else if (settleFails) {
            // One task: the drop answers, its refresh fails, the drop ends, then focus moves before React renders.
            settled = await page.evaluate(({ fail, settle }) => {
              window.failListing = true
              window.release(fail)
              return window.settle(settle)
            }, { fail, settle })
            await page.evaluate(() => { window.failListing = false })
          } else {
            await page.evaluate(({ fail, hold, stale }) => {
              if (hold) window.holdListing = true
              if (stale) {
                // Hold an earlier read, then answer the drop while it is still out.
                window.holdListing = true
                window.staleRead = window.reads + 1
                void window.refresh()
              }
              window.release(fail)
            }, { fail, hold: !!wait || !!settle, stale: !!stale })
          }
          if (wait || (settle && !settleFails) || (late && !lateFails)) {
            await page.waitForFunction(() => typeof window.releaseListing === 'function')
            for (const move of wait ?? []) await runMove(move)
            // One task: the drop refresh answers, the drop ends, then focus moves before React renders.
            if (settle) settled = await page.evaluate(({ rest, settle }) => { window.releaseListing(rest); return window.settle(settle) }, { rest, settle })
            else await page.evaluate(listing => window.releaseListing(listing), rest)
          }
          const count = rest.reduce((total, topic) => total + topic.notes.length, 0)
          await page.waitForFunction(count => !document.querySelector('.live-held-remove:disabled')
            && (count ? document.querySelectorAll('.live-held-sheet li').length === count : !document.querySelector('.live-held-chip')), count)
          await frame()
          steps.push(settle ? `the ${fail ? 'failed ' : ''}drop refresh ${settleFails ? 'fails' : 'answers'}, then focus moves to ${settle} before React renders`
            : lateFails ? 'the drop ends' : wait || late ? 'release the held listing' : fail ? 'release the failed drop' : 'release the successful drop')
          actual.push(await focus())
          if (settle) {
            check(`${name}: focus moved while the remove buttons were still disabled at ${width}`,
              settled?.busy && settled?.moved, JSON.stringify(settled))
          }
          if (stale) {
            // The superseded read answers last. Same check as the B520 rows: wait for the read to end, then a frame.
            const read = await page.evaluate(listing => { window.releaseListing(listing); return window.staleRead }, stale)
            await page.waitForFunction(read => window.readDone.has(read), read)
            await frame()
            steps.push(`the earlier read answers ${JSON.stringify(stale)}`)
            actual.push(await focus())
            const shown = await page.locator('.live-held-sheet li > span').allTextContents()
            const want = rest.flatMap(topic => topic.notes.map(note => note.text))
            check(`${name}: the superseded answer leaves the list at ${width}`, JSON.stringify(shown) === JSON.stringify(want), JSON.stringify(shown))
          }
          checkFocus(name, width, steps, actual, expected, label)
          if (alert) {
            const message = await page.getByRole('alert').allTextContents()
            check(`a failed drop shows the timeout alert at ${width}`, message.length === 1 && message[0] === alert, JSON.stringify(message))
          }
        }

        await open([t1([A, B])], size)
        await page.evaluate(listing => { window.onDrop = () => { window.listing = listing; return { ok: true } } }, [t1([A, C])])
        await removeButton(2).click()
        await page.getByRole('button', { name: 'Confirm: remove note 2', exact: true }).click()
        await waitForNotes([A, C])
        await page.locator('.live-held-remove:not(:disabled)').first().waitFor()
        await frame()
        checkFocus('control: an immediate drop of B focuses A when its refresh shows C', width,
          ['drop note 2 with an immediate response and listing'], [await focus()], ['A'], 'Remove note 1')

        // The drop's focusin listener goes when its plan applies: the render that enables the remove buttons again.
        const focusinListeners = () => page.evaluate(() => window.focusins())
        await open([t1([A, B, C])], size)
        const before = await focusinListeners()
        await page.evaluate(listing => { window.onDrop = () => { window.listing = listing; return { ok: true } } }, [t1([B, C])])
        await removeButton(1).click()
        await page.getByRole('button', { name: 'Confirm: remove note 1', exact: true }).click()
        await waitForNotes([B, C])
        await page.locator('.live-held-remove:not(:disabled)').first().waitFor()
        const applied = await focusinListeners(), landed = await focus()
        check(`a drop removes its focusin listener when its plan applies at ${width}`,
          applied === before && landed.name === 'B', JSON.stringify({ before, applied, landed }))

        // The drop's focusin listener stays until its plan applies. When the widget unmounts first, the listener goes
        // at unmount, and the end of the drop adds none back.
        await open([t1([A, B, C])], size)
        const idle = await focusinListeners()
        await page.evaluate(() => {
          window.onDrop = () => new Promise(resolve => { window.release = () => resolve({ ok: true }) })
        })
        await removeButton(1).first().click()
        await page.getByRole('button', { name: 'Confirm: remove note 1', exact: true }).click()
        await page.waitForFunction(() => typeof window.release === 'function' && document.querySelector('.live-held-remove:disabled'))
        const dropping = await focusinListeners()
        await page.evaluate(() => window.unmount())
        const unmounted = await focusinListeners()
        await page.evaluate(() => { window.listing = []; window.release() })
        await frame()
        const ended = await focusinListeners()
        check(`a drop watches focusin, and unmounting the widget during the drop removes the listener at ${width}`,
          dropping === idle + 1 && unmounted === idle && ended === idle, JSON.stringify({ idle, dropping, unmounted, ended }))
      }
    }

    // 3. Clear topic posts the id and the note count the user saw.
    await open(two)
    await page.getByRole('button', { name: 'Clear topic' }).first().click()
    await page.getByRole('button', { name: 'Tap again to clear 2 notes' }).click()
    await page.waitForFunction(() => window.calls.length === 1)
    check('clear topic posts {id, count, texts}', JSON.stringify((await calls())[0]) === JSON.stringify(['friday-notes/drop',
      { id: 'T1', count: 2, texts: ['Ring for 30 seconds.', 'Use the existing Twilio account.'] }]), JSON.stringify(await calls()))

    // 4. WCAG 2.4.11: walking back with Shift+Tab never puts focus under the top row, with or without the alert.
    for (const size of [[320, 640], [1280, 900]]) {
      for (const alert of [false, true]) {
        await open(long, size)
        if (alert) {
          await page.evaluate(() => { window.onDrop = () => { throw new Error('Those notes changed. Look at the list again.') } })
          await page.getByRole('button', { name: 'Remove note 14' }).click()
          await page.getByRole('button', { name: 'Confirm: remove note 14' }).click()
          await page.locator('.live-held-problem').waitFor()
          await page.locator('.live-held-remove:not(:disabled)').first().waitFor()
        }
        await page.locator('.live-held-clear').focus()
        const hidden = []
        for (let n = 0; n < 16; n++) {
          await page.keyboard.press('Shift+Tab')
          const box = await page.evaluate(() => {
            const at = document.activeElement, top = document.querySelector('.live-held-top'), body = document.querySelector('.live-held-body') || document.querySelector('.live-held-sheet')
            if (!at?.classList.contains('live-held-remove')) return null
            const r = at.getBoundingClientRect()
            return { label: at.getAttribute('aria-label'), top: r.top, bottom: r.bottom, cover: top.getBoundingClientRect().bottom, end: body.getBoundingClientRect().bottom }
          })
          // The 2px outline sits 2px outside the button: the ring must clear the top row and the scroll edge too.
          if (box && (box.top - 4 < box.cover - 0.5 || box.bottom + 4 > box.end + 0.5)) hidden.push(box)
        }
        const name = `${size[0]}${alert ? '-alert' : ''}`
        await page.screenshot({ path: path.join(SHOTS, `focus-${name}.png`) })
        check(`focus stays in view at ${name}`, hidden.length === 0, JSON.stringify(hidden))
      }
    }

    // 5. Removing the last note closes the sheet and focus goes to the call controls; a later note shows the chip only.
    const empty = async size => {
      await open([two[1]], size)
      await page.evaluate(() => { window.onDrop = () => { window.listing = []; return { ok: true } } })
      await page.getByRole('button', { name: 'Remove note 1' }).click()
      await page.getByRole('button', { name: 'Confirm: remove note 1' }).click()
      await page.locator('.live-held-chip').waitFor({ state: 'detached' })
    }
    for (const size of [[320, 640], [1280, 900]]) {
      // Escape with no notes reaches the rest of Live (which shrinks Live to its bubble).
      await empty(size)
      await page.evaluate(() => { window.escapes = 0; window.addEventListener('keydown', e => { if (e.key === 'Escape') window.escapes++ }) })
      await page.keyboard.press('Escape')
      check(`Escape is not swallowed with no notes at ${size[0]}`, await page.evaluate(() => window.escapes) === 1)
      // A note held later in the same call: no Escape in between.
      await empty(size)
      check(`an emptied list moves focus to Talk at ${size[0]}`, await page.evaluate(() => document.activeElement?.id) === 'talk')
      await setListing([topic('T3', 'New topic', [note('A new note.', 9)])])
      await page.locator('.live-held-chip').waitFor()
      check(`a later note shows the chip, not the sheet, at ${size[0]}`, await page.locator('.live-held-sheet').count() === 0)
      check(`the chip is closed at ${size[0]}`, await page.locator('.live-held-chip').getAttribute('aria-expanded') === 'false')
      check(`focus stays on Talk at ${size[0]}`, await page.evaluate(() => document.activeElement?.id) === 'talk')
      await page.screenshot({ path: path.join(SHOTS, `after-empty-${size[0]}.png`) })
    }

    // 6. Friday puts a draft on screen (show): the sheet opens once, when the list holds that revision, and scrolls to it.
    const rev = n => ({ rev: n, text: `Version ${n}. ` + 'Ring for 30 seconds, then push. '.repeat(30), skill: '/feature-dev', summary: 'S.', at: now + n })
    const drafted = (state, revs) => [topic('T9', 'Other', long[0].notes),
      { ...topic('T1', 'Urgent Call Spec', two[0].notes), draft: { state, error: null, chat: null, asked_close: false, revisions: revs.map(rev) } }]
    const requestDraft = (id, rev) => page.evaluate(args => window.showDraft(args), { id, rev })
    const readDone = read => page.waitForFunction(read => window.readDone.has(read), read)
    const receipts = () => page.evaluate(() => window.receipts)
    const afterLayout = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    const closeSheet = async () => {
      await page.keyboard.press('Escape')
      await page.locator('.live-held-sheet').waitFor({ state: 'detached' })
    }
    for (const size of [[320, 640], [1280, 900]]) {
      await open(drafted('drafting', [1, 2]), size)
      await closeSheet()
      // The revision is present, but Friday is still drafting it.
      await readDone(await requestDraft('T1', 2))
      await afterLayout()
      check(`a drafting revision does not open the sheet at ${size[0]}`, await page.locator('.live-held-sheet').count() === 0)
      check(`a drafting revision sends no receipt at ${size[0]}`, (await receipts()).length === 0)

      // A ready list can still lag behind the requested revision.
      await open(drafted('ready', [1]), size)
      await closeSheet()
      await readDone(await requestDraft('T1', 2))
      await afterLayout()
      check(`an older ready revision keeps the sheet closed at ${size[0]}`, await page.locator('.live-held-sheet').count() === 0)
      check(`an older ready revision sends no receipt at ${size[0]}`, (await receipts()).length === 0)
      await setListing(drafted('ready', [1, 2]))
      await page.locator('.live-held-sheet').waitFor()
      const block = page.locator('.live-held-draft[data-draft="T1"]')
      check(`show marks the draft at ${size[0]}`, await block.getAttribute('data-shown') === 'true')
      const seen = await block.evaluate(el => {
        const box = el.getBoundingClientRect(), body = document.querySelector('.live-held-body').getBoundingClientRect()
        return box.top >= body.top - 1 && box.top < body.bottom - 40
      })
      check(`show scrolls the draft into view at ${size[0]}`, seen)
      check(`the draft text is the new revision at ${size[0]}`, (await block.locator('.live-held-draft-text').textContent()).startsWith('Version 2.'))
      await page.waitForFunction(() => window.receipts.length === 1)
      const [receipt] = await receipts()
      check(`receipt names the draft drawn at ${size[0]}`, receipt.id === 'T1' && receipt.rev === 2 && receipt.text === rev(2).text)
      await page.screenshot({ path: path.join(SHOTS, `show-draft-${size[0]}.png`) })

      // A failed request cannot use a matching draft from the last successful read.
      await page.evaluate(() => { window.onList = () => { throw new Error('Refresh failed.') } })
      await readDone(await requestDraft('T1', 2))
      await page.evaluate(() => { window.onList = () => ({ topics: window.listing }) })
      await setListing(drafted('ready', [1, 2]))
      check(`a failed request sends no receipt at ${size[0]}`, (await receipts()).length === 1)

      // Dismiss the sheet before this request loads. A late read must leave it closed.
      await page.evaluate(list => {
        window.onList = () => new Promise(resolve => {
          window.finishList = () => { window.listing = list; resolve({ topics: list }) }
        })
      }, drafted('ready', [1, 2, 3]))
      const delayed = await requestDraft('T1', 3)
      await page.waitForFunction(() => typeof window.finishList === 'function')
      await closeSheet()
      await page.evaluate(() => { window.finishList(); window.onList = () => ({ topics: window.listing }) })
      await readDone(delayed)
      check(`a late refresh leaves the dismissed sheet closed at ${size[0]}`, await page.locator('.live-held-sheet').count() === 0)
      await requestDraft('T1', 3)
      await page.waitForFunction(() => window.receipts.length === 2)
      check(`only the fresh offer gets a receipt after close at ${size[0]}`, (await receipts())[1].text === rev(3).text)

      // Closed again, a later refresh does not reopen it: one open per request.
      await closeSheet()
      await setListing(drafted('ready', [1, 2, 3, 4]))
      check(`a refresh after close keeps the sheet closed at ${size[0]}`, await page.locator('.live-held-sheet').count() === 0)
      // A request for a topic that is not in the list never opens the sheet.
      await readDone(await requestDraft('gone', 1))
      check(`show for an unknown topic opens nothing at ${size[0]}`, await page.locator('.live-held-sheet').count() === 0)
      await readDone(await requestDraft('T1', 3))
      check(`a newer revision sends no receipt for an older one at ${size[0]}`, (await receipts()).length === 2)

      // The collapsed call keeps the sheet mounted inside a hidden stage.
      await open(drafted('ready', [1, 2]).slice(-1), size)
      await closeSheet()
      const stage = page.locator('.live-center')
      await stage.evaluate(el => { el.style.display = 'none' })
      await requestDraft('T1', 2)
      const shownText = page.locator('[data-shown="true"] .live-held-draft-text')
      await shownText.waitFor({ state: 'attached' })
      await afterLayout()
      check(`hidden draft text sends no receipt at ${size[0]}`, !(await shownText.isVisible()) && (await receipts()).length === 0)
      await stage.evaluate(el => { el.style.display = '' })
      await page.waitForFunction(() => window.receipts.length === 1)
      check(`the same request gets a receipt when the text appears at ${size[0]}`, (await receipts())[0].text === rev(2).text)

      // A background page can still have draft text with a positive intersection.
      await open(drafted('ready', [1, 2]).slice(-1), size)
      await closeSheet()
      await page.evaluate(() => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
        const NativeObserver = window.IntersectionObserver
        window.IntersectionObserver = class extends NativeObserver {
          constructor(callback, options) {
            super((entries, observer) => {
              callback(entries, observer)
              if (entries.some(entry => entry.intersectionRatio > 0 && entry.target.matches('.live-held-draft-text'))) {
                window.draftIntersectionChecked = true
              }
            }, options)
          }
        }
      })
      await requestDraft('T1', 2)
      await page.waitForFunction(() => window.draftIntersectionChecked)
      check(`a hidden page sends no draft receipt at ${size[0]}`, (await receipts()).length === 0)
    }

    // 7. A second refresh takes over the open request, regardless of when the first fetch settles.
    for (const size of [[320, 640], [1280, 900]]) {
      for (const newerFirst of [false, true]) {
        const label = `${newerFirst ? 'newer first' : 'older first'} at ${size[0]}`
        await open(drafted('ready', [1]), size)
        await closeSheet()
        await page.evaluate(() => {
          window.readsPending = []
          window.onList = () => new Promise(resolve => window.readsPending.push(resolve))
        })
        const answer = (index, topics) => page.evaluate(({ index, topics }) => window.readsPending[index]({ topics }), { index, topics })
        const first = await requestDraft('T1', 2)
        await page.waitForFunction(() => window.readsPending.length === 1)
        const second = await page.evaluate(() => { void window.refresh(); return window.reads })
        await page.waitForFunction(() => window.readsPending.length === 2)
        if (!newerFirst) {
          await answer(0, drafted('ready', [1, 2]))
          await readDone(first)
          await afterLayout()
          check(`the superseded response cannot open the sheet, ${label}`, await page.locator('.live-held-sheet').count() === 0)
          check(`the superseded response sends no receipt, ${label}`, (await receipts()).length === 0)
        }
        await answer(1, drafted('ready', [1, 2]))
        await readDone(second)
        await page.waitForFunction(() => window.receipts.length > 0).catch(() => {})
        const [receipt] = await receipts()
        check(`the newer refresh opens the matching draft and sends a receipt, ${label}`, receipt?.rev === 2 && receipt.text === rev(2).text)
        if (newerFirst) {
          await answer(0, drafted('ready', [1]))
          await readDone(first)
          await afterLayout()
          const text = page.locator('.live-held-draft-text')
          check(`the late response keeps the newer draft on screen, ${label}`, await text.count() === 1 && await text.textContent() === rev(2).text)
        }
        check(`two refreshes produce one receipt, ${label}`, (await receipts()).length === 1)
      }
    }
  } catch (error) {
    failed++
    console.log(`FAIL ${error.stack}`)
  } finally {
    await page?.close().catch(() => {})
    await browser?.close?.().catch(() => {})
  }
  console.log(failed ? `${failed} failed` : 'all passed')
  process.exitCode = failed ? 1 : 0
}
main()
