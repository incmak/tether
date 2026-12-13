const assert = require('node:assert/strict')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser } = require('./browser_test_helper.cjs')

const filler = Array.from({ length: 5 }, (_, index) => index + 1)
const tallSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="3000" viewBox="0 0 1000 3000"><rect width="1000" height="3000" fill="#888"/></svg>'

async function openFixture(page, content, script) {
  const fillerRows = side => filler.map(index =>
    `<div class="filler" data-msg-id="${side}-${index}">Filler row ${index}</div>`,
  ).join('')
  await page.setContent(`<!doctype html>
    <style>
      .view { width: 600px; height: 400px; overflow-y: auto; overflow-anchor: none; }
      .filler { min-height: 180px; }
      .view img { display: block; width: 100%; }
      .view p { line-height: 24px; }
    </style>
    <div class="view">
      ${fillerRows('before')}
      <div data-msg-id="target">${content}</div>
      ${fillerRows('after')}
    </div>`)
  await page.addScriptTag({ content: script })
}

async function resizeBox(page) {
  return page.evaluate(() => {
    const view = document.querySelector('.view')
    const box = view.querySelector('.box')
    const caption = view.querySelector('.caption')
    const measure = () => {
      const viewTop = view.getBoundingClientRect().top
      const rect = box.getBoundingClientRect()
      return { top: rect.top - viewTop, bottom: rect.bottom - viewTop, height: rect.height,
        captionTop: caption.getBoundingClientRect().top - viewTop, viewHeight: view.clientHeight }
    }
    view.scrollTop += measure().top + 150
    const start = measure()
    const anchor = window.readingAnchor.takeReadingAnchor(view)
    view.style.width = '300px'
    const restored = anchor && window.readingAnchor.restoreReadingAnchor(view, anchor)
    return { start, end: measure(), restored, target: anchor?.target?.kind ?? null }
  })
}

async function visibleBlock(page, script) {
  await openFixture(page, '<div class="box" style="aspect-ratio: 1 / 3; background: #888"></div><p class="caption">Caption below the block.</p>', script)
  const state = await resizeBox(page)
  const { start, end, restored } = state
  assert.ok(Math.abs(start.top + 150) <= 1 && start.captionTop >= start.viewHeight,
    `Expected the block at -150px and its caption below the view: ${JSON.stringify(state)}`)
  assert.ok(restored && end.top < 0 && end.bottom > 50, `Expected the view to stay inside the block: ${JSON.stringify(state)}`)
  console.log(`PASS Visible block with offscreen caption: ${JSON.stringify(state)}`)
}

async function imageRatio(page, script) {
  await openFixture(page, `<img class="box" alt="Tall fixture image" src="data:image/svg+xml,${encodeURIComponent(tallSvg)}"><p class="caption">Caption below the image.</p>`, script)
  await page.locator('.box').evaluate(image => image.decode())
  const state = await resizeBox(page)
  const { start, end, restored } = state
  assert.ok(Math.abs(start.top + 150) <= 1 && start.captionTop >= start.viewHeight,
    `Expected the image at -150px and its caption below the view: ${JSON.stringify(state)}`)
  assert.ok(restored && Math.abs(end.top - (-150 * end.height / start.height)) <= 1,
    `Expected the image to keep its proportional offset: ${JSON.stringify(state)}`)
  console.log(`PASS Image ratio: ${JSON.stringify(state)}`)
}

async function textLine(page, script) {
  const paragraphs = Array.from({ length: 30 }, (_, index) =>
    `<p>Paragraph ${index + 1}. ${'This line keeps its position when the view changes width. '.repeat(3).trim()}</p>`,
  ).join('')
  await openFixture(page, paragraphs, script)
  const state = await page.evaluate(() => {
    const view = document.querySelector('.view')
    const paragraph = view.querySelector('[data-msg-id="target"] p:nth-child(20)')
    const viewTop = () => view.getBoundingClientRect().top
    const paragraphTop = () => paragraph.getBoundingClientRect().top - viewTop()
    view.scrollTop += paragraphTop() + 6
    const start = paragraphTop()
    const anchor = window.readingAnchor.takeReadingAnchor(view)
    view.style.width = '300px'
    const restored = anchor && window.readingAnchor.restoreReadingAnchor(view, anchor)
    const target = anchor?.target
    let top = null
    if (target?.kind === 'text') {
      const range = document.createRange()
      range.setStart(target.text, target.index)
      range.setEnd(target.text, target.index + 1)
      const rect = range.getClientRects()[0]
      if (rect) top = rect.top - viewTop()
    }
    return { start, restored, kind: target?.kind, offset: target?.offset, top }
  })
  assert.ok(Math.abs(state.start + 6) <= 1 && state.restored && state.kind === 'text' && state.top !== null
    && Math.abs(state.top - state.offset) <= 1, `Expected the same character offset after resize: ${JSON.stringify(state)}`)
  console.log(`PASS Text line: ${JSON.stringify(state)}`)
}

async function longTranscript(page, script) {
  await openFixture(page, '', script)
  const results = await page.evaluate(() => {
    const view = document.querySelector('.view')
    view.innerHTML = Array.from({ length: 1000 }, (_, i) => `<div data-msg-id="${i}" style="height:64px">${i}</div>`).join('')
    let reads = 0
    for (const row of view.children) {
      const rect = row.getBoundingClientRect.bind(row)
      row.getBoundingClientRect = () => { reads++; return rect() }
    }
    view.scrollTop = 940 * 64 + 4
    const anchor = window.readingAnchor.takeReadingAnchor(view)
    const measured = reads
    view.children[500].innerHTML = '<span data-msg-id="nested">Child</span>'
    view.children[501].hidden = true
    view.scrollTop = 500 * 64 + 38
    const nested = window.readingAnchor.takeReadingAnchor(view)
    view.scrollTop = 501 * 64
    return [anchor.id, measured, nested.id, window.readingAnchor.takeReadingAnchor(view).id]
  })
  assert.equal(results[0], '940')
  assert.ok(results[1] < 16, 'measured ' + results[1] + ' rows')
  assert.deepEqual(results.slice(2), ['500', '502'])
  console.log('PASS 1000 rows, nested replies and hidden rows', results)
}

async function main() {
  const script = esbuild.buildSync({
    entryPoints: [path.join(__dirname, 'src/readingAnchor.ts')],
    bundle: true, write: false, format: 'iife', globalName: 'readingAnchor',
  }).outputFiles[0].text
  const browser = await getBrowser({ local: !process.env.TETHER_CDP_URL })
  try {
    const context = await browser.newContext({ serviceWorkers: 'block' })
    try {
      const page = await context.newPage()
      for (const run of [visibleBlock, imageRatio, textLine, longTranscript]) await run(page, script)
    } finally {
      await context.close()
    }
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
