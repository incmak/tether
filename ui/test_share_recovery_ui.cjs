// Hold real Share requests in browser fixtures. No request reaches the live server.
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, shotsDir, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = shotsDir('share-recovery')
const reviewOnly = process.argv.includes('--review')
const catalogOnly = process.argv.includes('--catalog')
const ORIGIN = `http://share-recovery-${process.pid}.localhost`
const API = '/mobile/api/'
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.woff2': 'font/woff2' }
const PIXEL = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a38sAAAAASUVORK5CYII=', 'base64')
const pane = { id: '%1', tmux_session: '$1', label: 'fixture:0.0', pane_name: 'Fixture', agent: 'claude', dir: '/fixture', state: 'Idle', writable: true, thread: 't1', approval: null, ask: null }
const fixture = {
  sessions: { sessions: [pane], default_thread: pane.thread },
  chat: { messages: [], busy: false, session: pane.id, thread: pane.thread, agent: pane.agent, writable: true, earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, mode: 'default', notices: [] }, subagents: { main: null, agents: [], tasks: [] },
  host: { name: 'Fixture server', office: false }, 'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  'work/board': { revision: 1, projects: [], items: [], stages: [] }, catalog: { commands: [], plugins: [], mcp: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, 'codex-runs': { pane: pane.id, running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  'autonomy/review': { due: false, new: 0, disputed: 0, total: 0, groups: [] },
  undo: { entries: [], next_undo: null, next_redo: null, next_undo_label: null, next_redo_label: null },
  usage: { claude: null, codex: null },
  'share/uploads': { uploads: [] },
}
const file = (name, kind = 'other') => ({ id: name, name, size: 4, kind, mime: 'application/octet-stream', created: '2025-10-20T00:00:00Z', modified: '2025-10-20T00:00:00Z', has_thumb: false, source: 'you' })
const listing = (files = [], next = null) => ({ files, next, usage: { used: files.length * 4, quota: 100000, count: files.length } })

function held(label) {
  const received = Promise.withResolvers()
  const reply = Promise.withResolvers()
  return {
    async wait() {
      let timer
      try {
        await Promise.race([received.promise, new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error(`No request for ${label}`)), 7000)
        })])
      } finally { clearTimeout(timer) }
    },
    release: reply.resolve,
    async route(route) { received.resolve(); await route.fulfill(await reply.promise) },
  }
}

async function openShare(page, width) {
  const nav = page.locator(width === 320 ? '.phone-tabbar' : '.app-rail')
  await nav.getByRole('button', { name: 'More', exact: true }).click()
  if (width === 320) await page.getByRole('menuitem', { name: 'Share', exact: true }).click()
  else await page.getByRole('dialog', { name: 'More', exact: true }).getByRole('button', { name: 'Share', exact: true }).click()
  await page.getByRole('heading', { name: 'Share', exact: true }).waitFor()
}

async function withShare(context, width, api, exercise) {
  assert.ok(context.pages().length < 3, 'shared browser has room for the fixture tab')
  const page = await context.newPage()
  const pageErrors = [], traffic = []
  const prefs = prefsStore({ prefs: { selected: pane.id, voiceOff: true, theme: 'light' } })
  try {
    page.on('pageerror', error => pageErrors.push(error.message))
    // A failure prints the requests and the page, because the search cases fail only sometimes (B1321).
    const note = (kind, request) => { if (request.url().includes('/share/') || request.isNavigationRequest()) traffic.push(`${kind} ${request.method()} ${request.url().slice(ORIGIN.length)}`) }
    page.on('request', request => note('sent', request))
    page.on('requestfinished', request => note('done', request))
    page.on('requestfailed', request => note('failed', request))
    page.setDefaultTimeout(7000)
    await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.addInitScript(() => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('fixture'))
      localStorage.clear()
      const fetchRequest = window.fetch.bind(window)
      // Deliver the held page and usage responses even if cancellation has already arrived.
      window.fetch = (input, init) => {
        const url = new URL(input instanceof Request ? input.url : input, location.href)
        const heldList = url.searchParams.get('cursor') === 'old-cursor' || url.searchParams.get('limit') === '1'
        return url.pathname.endsWith('/share/list') && heldList
          ? fetchRequest(input, { ...init, signal: undefined }) : fetchRequest(input, init)
      }
    })
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== ORIGIN) return route.abort('blockedbyclient')
      if (url.pathname.startsWith(API)) {
        const endpoint = url.pathname.slice(API.length)
        if (endpoint.endsWith('stream')) return route.fulfill({ status: 204 })
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
        const answer = api(endpoint, url, request)
        if (typeof answer === 'function') return answer(route)
        if (answer?.status) return route.fulfill(answer)
        if (endpoint === 'share/raw/photo.png') return route.fulfill({ contentType: 'image/png', body: PIXEL })
        if (endpoint.startsWith('share/raw/')) return route.fulfill({ contentType: 'text/plain', body: 'Fixture preview' })
        return route.fulfill({ json: answer ?? fixture[endpoint] ?? {} })
      }
      if (!url.pathname.startsWith('/chat/')) return route.fulfill({ status: 404 })
      const asset = path.resolve(DIST, '.' + (url.pathname === '/chat/' ? '/index.html' : url.pathname.slice(5)))
      if (!asset.startsWith(DIST + path.sep)) return route.fulfill({ status: 404 })
      const body = await fs.readFile(asset).catch(() => null)
      return route.fulfill(body ? { body, contentType: MIME[path.extname(asset)] || 'application/octet-stream' } : { status: 404 })
    })
    await page.goto(`${ORIGIN}/chat/?session=%251`)
    await openShare(page, width)
    await exercise(page)
    assert.deepEqual(pageErrors, [])
  } catch (error) {
    const state = await page.evaluate(() => {
      const region = document.querySelector('.share')
      return { text: (region ?? document.body).innerText, html: region?.outerHTML.slice(0, 6000), inert: region?.closest('[inert]')?.className, dialogs: [...document.querySelectorAll('[role="dialog"], [aria-modal="true"]')].map(node => node.outerHTML.slice(0, 200)) }
    }).catch(String)
    console.log(`page at the failure: ${JSON.stringify(state)}\n${traffic.join('\n')}`)
    if (pageErrors.length) throw new Error(`${pageErrors.join('\n')}\n${error.message}`)
    throw error
  } finally {
    await page.close()
  }
}

const rows = page => page.locator('.share .sh-tile')
const share = page => page.getByRole('region', { name: 'Share', exact: true })
const tile = (page, name) => page.locator(`.share button.sh-tile[aria-label^="${name},"]`)
const toolbar = page => share(page).getByRole('toolbar', { name: 'Selected files' })
const search = page => share(page).getByRole('searchbox', { name: 'Search Share' })
const chooseView = (page, name) => share(page).getByRole('navigation', { name: 'Show' }).getByRole('button', { name, exact: true }).click()
const nextPaint = page => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))

async function selectFile(page, name) {
  const select = share(page).getByRole('button', { name: 'Select', exact: true })
  if (await select.isVisible()) await select.click()
  await tile(page, name).click()
  await toolbar(page).waitFor()
}

async function stalePage(context, width, newView, check) {
  const oldPage = held('the old next page'), newList = held(`the ${newView} listing`)
  const oldFirst = file('previous-view.bin'), oldSecond = file('late-page.bin')
  const fresh = file('wanted.txt', 'text'), freshNext = file('wanted-next.txt', 'text')
  await withShare(context, width, (endpoint, url) => {
    if (endpoint !== 'share/list') return
    const query = url.searchParams
    if (query.has('source')) return listing()
    if (query.get('cursor') === 'old-cursor') return oldPage.route
    if (query.get('cursor') === 'wanted-cursor') return listing([freshNext])
    if (query.get('kind') === 'doc' || query.get('q') === 'wanted' || query.get('trash') === '1') return newList.route
    return listing([oldFirst], 'old-cursor')
  }, async page => {
    await page.getByRole('button', { name: /^previous-view\.bin,/ }).waitFor()
    await oldPage.wait()
    const stale = page.getByRole('button', { name: /^previous-view\.bin,/ })
    const inactive = async () => !(await stale.isVisible()) || await stale.isDisabled()
    if (newView === 'Search') {
      await page.getByRole('searchbox', { name: 'Search Share' }).fill('wanted')
      check('Search: previous rows are inactive during debounce', await inactive())
    } else {
      await share(page).getByRole('button', { name: newView, exact: true }).click()
    }
    await newList.wait()
    check(`${newView}: previous rows are inactive while the first page waits`, await inactive())
    await page.screenshot({ path: path.join(SHOTS, `waiting-${newView}-${width}.png`) })

    newList.release({ json: listing([fresh], 'wanted-cursor') })
    await page.getByRole('button', { name: /^wanted\.txt,/ }).waitFor()
    const next = page.getByRole('button', { name: /^wanted-next\.txt,/ })
    check(`${newView}: its next page can load while the old request waits`, await next.waitFor({ timeout: 2000 }).then(() => true, () => false))
    const response = page.waitForResponse(r => new URL(r.url()).searchParams.get('cursor') === 'old-cursor')
    oldPage.release(newView === 'Trash' ? { status: 500, json: { error: 'Old list failed' } } : { json: listing([oldSecond]) })
    await (await response).finished()
    // Let the completed fetch, state update, and next paint finish before reading the grid.
    await nextPaint(page)
    if (newView === 'Trash') check('Trash: an error from the old page stays out of the new view', await share(page).getByText('Old list failed').count() === 0)
    else check(`${newView}: a late next page stays out of the new list`, await page.getByRole('button', { name: /^late-page\.bin,/ }).count() === 0)
    await page.screenshot({ path: path.join(SHOTS, `results-${newView}-${width}.png`) })
  })
}

async function queue(context, width, firstFails, check) {
  const pending = new Map(['one.bin', 'two.bin', 'three.bin'].map(name => [name, held(name)]))
  const started = [], files = []
  const outcome = firstFails ? 'after a failure' : 'after a success'
  await withShare(context, width, (endpoint, url, request) => {
    if (endpoint === 'share/list') return listing(url.searchParams.has('source') ? [] : files)
    if (endpoint !== 'share/upload') return
    const name = decodeURIComponent(request.headers()['x-file-name'])
    started.push(name)
    return pending.get(name).route
  }, async page => {
    await share(page).locator('input[type=file]').setInputFiles([...pending.keys()].map(name => ({ name, mimeType: 'application/octet-stream', buffer: Buffer.from('test') })))
    await Promise.all([...pending.values()].slice(0, 2).map(upload => upload.wait()))
    check(`only two transfers start before a slot opens (${outcome})`, started.length === 2)
    await page.screenshot({ path: path.join(SHOTS, `queue-${firstFails ? 'error' : 'ok'}-${width}.png`) })
    await page.locator(width === 320 ? '.phone-tabbar' : '.app-rail').getByRole('button', { name: 'Home', exact: true }).click()
    await share(page).waitFor({ state: 'hidden' })

    const thirdRequest = page.waitForRequest(request => request.headers()['x-file-name'] === 'three.bin', { timeout: 3000 }).catch(() => null)
    const finish = name => {
      const published = file(name)
      files.push(published)
      pending.get(name).release({ json: { file: published } })
    }
    if (firstFails) pending.get('one.bin').release({ status: 507, json: { error: 'Fixture disk error' } })
    else finish('one.bin')
    const third = await thirdRequest
    check(`the waiting transfer starts while Share is closed (${outcome})`, third !== null)
    if (!third) { finish('two.bin'); return }

    await openShare(page, width)
    const uploads = share(page).getByRole('complementary', { name: 'Uploads' })
    check(`reopening Share shows the active queue (${outcome})`, await uploads.isVisible())
    finish('two.bin')
    finish('three.bin')
    for (const { name } of files) await page.getByRole('button', { name: new RegExp(`^${name.replace('.', '\\.')},`) }).waitFor()
    check(`each transfer starts once and completed files appear on return (${outcome})`, new Set(started).size === 3 && started.length === 3 && await rows(page).count() === files.length)
    if (firstFails) {
      await uploads.getByText('Fixture disk error').waitFor()
      await uploads.getByRole('button', { name: 'Close uploads' }).click()
      check('the failure stays visible until dismissed', !(await uploads.isVisible()))
    }
  })
}

async function searchClearsActions(context, width, target, check) {
  const alpha = file('alpha.txt', 'text'), beta = file('beta.txt', 'text')
  const filtered = held('search results')
  await withShare(context, width, (endpoint, url) => {
    if (endpoint !== 'share/list') return
    if (url.searchParams.has('source')) return listing()
    return url.searchParams.has('q') ? filtered.route : listing([alpha, beta])
  }, async page => {
    const action = target === 'selection' ? toolbar(page) : share(page).getByRole('complementary', { name: 'Preview of alpha.txt' })
    if (target === 'selection') await selectFile(page, alpha.name)
    else await tile(page, alpha.name).click()
    await action.waitFor()

    const start = Date.now()
    await page.clock.install({ time: start })
    await page.clock.pauseAt(start + 1000)
    await search(page).fill('alpha')
    check(`search closes the ${target} before debounce ends`, !(await action.isVisible()))
    await page.clock.runFor(250)
    await filtered.wait()
    await page.clock.resume()
    check(`search keeps the ${target} closed while its list waits`, !(await action.isVisible()))
    filtered.release({ json: listing([alpha]) })
    await tile(page, alpha.name).waitFor()
    check(`matching results do not reopen the ${target}`, !(await action.isVisible()))
    if (target === 'selection') {
      check('the matching file is no longer selected', await share(page).getByRole('button', { name: 'Select alpha.txt', exact: true }).getAttribute('aria-pressed') === 'false')
    }
  })
}

async function retryFeedback(context, width, check) {
  const attempt = held('the retry request')
  const error = { status: 503, json: { error: 'Share could not load this list.' } }
  const alpha = file('alpha.txt', 'text')
  let reads = 0
  await withShare(context, width, (endpoint, url) => {
    if (endpoint !== 'share/list') return
    if (url.searchParams.has('source')) return listing()
    reads++
    return reads === 1 ? error : reads === 2 ? attempt.route : listing([alpha])
  }, async page => {
    const retry = share(page).getByRole('button', { name: 'Try again', exact: true })
    await retry.press('Enter')
    await attempt.wait()
    const busy = share(page).getByRole('button', { name: 'Trying again…', exact: true })
    check('Retry keeps a disabled busy control while the request waits', await busy.isVisible() && await busy.isDisabled())
    check('Retry keeps the error visible and makes one request', reads === 2 && await share(page).getByRole('alert').isVisible())
    await page.screenshot({ path: path.join(SHOTS, `retry-pending-${width}.png`) })
    attempt.release(error)
    const failed = share(page).getByText(/^Still failing\. Tried at /)
    check('a failed retry reports when it was tried', await failed.waitFor({ timeout: 2000 }).then(() => true, () => false))
    await page.screenshot({ path: path.join(SHOTS, `retry-failed-${width}.png`) })

    await retry.press('Enter')
    await tile(page, alpha.name).waitFor()
    check('a successful retry removes the error and shows the files', reads === 3 && !(await share(page).getByRole('alert').isVisible()))
  })
}

async function undoKeepsRows(context, width, target, check) {
  const deleted = file('alpha.txt', 'text')
  const opened = target === 'preview' ? file('beta.txt', 'text') : file('photo.png', 'image')
  const restore = held('Undo to reach the server'), reload = held('the list refresh after Undo')
  let removed = false, restored = false
  const original = listing([deleted, opened])
  await withShare(context, width, (endpoint, url) => {
    if (endpoint === 'share/delete') { removed = true; return { ok: true } }
    if (endpoint === 'share/restore') { restored = true; return restore.route }
    if (endpoint !== 'share/list') return
    if (url.searchParams.has('source')) return listing()
    return restored ? reload.route : removed ? { ...original, files: [opened] } : original
  }, async page => {
    await selectFile(page, deleted.name)
    await toolbar(page).getByRole('button', { name: 'Delete', exact: true }).click()
    await tile(page, deleted.name).waitFor({ state: 'hidden' })
    check('moving a file to Trash keeps its bytes in storage usage', await share(page).locator('.sh-usage').textContent() === '8 B of 100 KB')
    await share(page).getByRole('button', { name: 'Undo', exact: true }).click()
    await restore.wait()
    await tile(page, opened.name).click()
    if (target === 'viewer' && width === 1280) {
      await share(page).getByRole('button', { name: `Open ${opened.name} full screen` }).click()
    }
    const surface = target === 'preview'
      ? share(page).getByRole('complementary', { name: `Preview of ${opened.name}` })
      : page.getByRole('dialog', { name: opened.name, exact: true })
    await surface.waitFor()
    restore.release({ json: { ok: true, files: [deleted] } })
    await reload.wait()
    check(`Undo keeps the loaded row and its ${target} while the current list refreshes`, await tile(page, opened.name).isVisible() && await surface.isVisible())
    await page.screenshot({ path: path.join(SHOTS, `undo-${target}-pending-${width}.png`) })

    reload.release({ json: listing([deleted]) })
    await tile(page, deleted.name).waitFor()
    check(`the ${target} closes when the refreshed list loses its file`, !(await surface.isVisible()))
    check('Undo restores the file in the refreshed list', await tile(page, opened.name).count() === 0)
  })
}

const catalogCases = [
  { action: 'Delete', destination: 'Docs' },
  { action: 'Delete', destination: 'Trash', paged: true },
  { action: 'Restore', destination: 'All' },
  { action: 'Rename', destination: 'Docs' },
  { action: 'Delete', destination: 'All', reopen: true },
]

async function lateMutation(context, width, { action, destination, paged, reopen }, listBeforeSave, check) {
  const deletedAt = '2025-10-22T00:00:00Z'
  const fromTrash = action === 'Restore'
  const alpha = { ...file('alpha.txt', 'text'), created: '2025-10-21T00:00:00Z', deleted_at: fromTrash ? deletedAt : undefined }
  const beta = { ...file('beta.txt', 'text'), deleted_at: destination === 'Trash' ? deletedAt : undefined }
  const picked = paged ? { ...beta, ...file('archived.txt', 'text') } : beta
  const renamed = { ...alpha, name: 'renamed.txt' }
  const changed = action === 'Rename' ? { ...renamed, name: listBeforeSave ? renamed.name : 'latest.txt' }
    : { ...alpha, deleted_at: fromTrash ? undefined : deletedAt }
  const before = [alpha, beta, ...(paged ? [picked] : [])]
  const oldUsage = action === 'Delete' && destination === 'Docs' && listBeforeSave ? held('usage after an upload') : null
  const upload = file('upload.bin')
  // A concurrent upload changes the catalog total. Moving a file to Trash still counts toward usage.
  const after = [changed, ...before.slice(1), file('added.png', 'image'), ...(oldUsage ? [upload] : [])]
  let catalog = before
  const reply = held(`${action} reply`)
  const label = `${action} ${reopen ? 'with Share reopened' : `to ${destination}`} with a list read ${listBeforeSave ? 'before' : 'after'} the save`
  const matching = (files, trash, docs) => files.filter(file => Boolean(file.deleted_at) === trash && (!docs || file.kind === 'text'))
  const names = files => files.map(file => file.name).sort().join(', ')
  const shownNames = page => rows(page).evaluateAll(tiles => tiles.map(tile => tile.getAttribute('aria-label').split(',')[0]).sort().join(', '))
  const usageText = files => `${files.reduce((sum, file) => sum + file.size, 0)} B of 100 KB`
  await withShare(context, width, (endpoint, url) => {
    if (endpoint === `share/${action.toLowerCase()}`) return reply.route
    if (oldUsage && endpoint === 'share/upload') {
      catalog = [...catalog, upload]
      return { file: upload }
    }
    if (endpoint !== 'share/list') return
    if (url.searchParams.has('source')) return listing()
    if (oldUsage && url.searchParams.get('limit') === '1') return oldUsage.route
    const trash = url.searchParams.has('trash')
    const files = matching(catalog, trash, url.searchParams.get('kind') === 'doc')
    const index = Number(url.searchParams.get('cursor') || '0')
    const next = paged && trash && index + 1 < files.length ? String(index + 1) : null
    return { ...listing(paged && trash ? files.slice(index, index + 1) : files, next), usage: listing(catalog).usage }
  }, async page => {
    if (fromTrash) await chooseView(page, 'Trash')
    if (action === 'Rename') {
      await tile(page, alpha.name).click()
      const preview = share(page).getByRole('complementary', { name: `Preview of ${alpha.name}` })
      await preview.getByRole('button', { name: 'Rename', exact: true }).click()
      await preview.getByRole('textbox', { name: 'File name' }).fill(renamed.name)
      await preview.getByRole('button', { name: 'Close preview', exact: true }).click()
    } else {
      await selectFile(page, alpha.name)
      await toolbar(page).getByRole('button', { name: action, exact: true }).click()
    }
    await reply.wait()
    if (!listBeforeSave) catalog = after
    if (reopen) {
      await toolbar(page).getByRole('button', { name: 'Clear selection' }).click()
      const nav = page.locator(width === 320 ? '.phone-tabbar' : '.app-rail')
      await nav.getByRole('button', { name: 'Home', exact: true }).click()
      await share(page).waitFor({ state: 'hidden' })
      await openShare(page, width)
    } else {
      await chooseView(page, destination)
    }
    const targetRows = files => matching(files, destination === 'Trash', destination === 'Docs')
    await selectFile(page, picked.name)
    assert.equal(await shownNames(page), names(targetRows(catalog)), 'initial destination list matches the intended read order')
    assert.equal(await share(page).locator('.sh-usage').textContent(), usageText(catalog))
    if (oldUsage) {
      await share(page).locator('input[type=file]').setInputFiles({ name: upload.name, mimeType: upload.mime, buffer: Buffer.from('test') })
      await oldUsage.wait()
    }
    const usageBeforeSave = listing(catalog).usage
    await page.evaluate(name => {
      const region = document.querySelector('.share')
      const button = `button[aria-label="Select ${name}"][aria-pressed="true"]`
      window.shareSelectionLost = false
      new MutationObserver(() => {
        if (!region.querySelector(button) || !region.querySelector('[role="toolbar"]')) window.shareSelectionLost = true
      }).observe(region, { attributes: true, childList: true, subtree: true })
    }, picked.name)

    catalog = after
    const response = page.waitForResponse(r => new URL(r.url()).pathname === API + `share/${action.toLowerCase()}`)
    reply.release({ json: { ok: true, files: [action === 'Rename' ? renamed : changed] } })
    await (await response).finished()
    if (!reopen && action !== 'Rename') {
      await share(page).locator('.sh-toast').filter({ hasText: fromTrash ? 'Restored alpha.txt.' : 'Moved alpha.txt to Trash.' }).waitFor()
    }
    await nextPaint(page)
    const expected = { names: names(targetRows(after)), usage: usageText(after) }
    await page.waitForFunction(({ names, usage }) => {
      const shown = [...document.querySelectorAll('.share .sh-tile')].map(tile => tile.getAttribute('aria-label').split(',')[0]).sort().join(', ')
      return shown === names && document.querySelector('.share .sh-usage')?.textContent === usage
    }, expected, { timeout: 2500 }).catch(() => {})
    check(`${label} matches the fresh list`, await shownNames(page) === expected.names)
    check(`${label} matches the catalog usage`, await share(page).locator('.sh-usage').textContent() === expected.usage)
    check(`${label} keeps the new selection`, await toolbar(page).isVisible()
      && await share(page).getByRole('button', { name: `Select ${picked.name}`, exact: true }).getAttribute('aria-pressed') === 'true'
      && !await page.evaluate(() => window.shareSelectionLost))
    if (oldUsage) {
      const response = page.waitForResponse(r => new URL(r.url()).pathname === API + 'share/list' && new URL(r.url()).searchParams.get('limit') === '1')
      oldUsage.release({ json: { ...listing(), usage: usageBeforeSave } })
      await (await response).finished()
      await nextPaint(page)
      check('an older upload usage reply leaves the refreshed total in place', await share(page).locator('.sh-usage').textContent() === expected.usage)
    }
    await page.screenshot({ path: path.join(SHOTS, `catalog-${action.toLowerCase()}-${destination.toLowerCase()}-${listBeforeSave ? 'before' : 'after'}-save-${width}.png`) })
  })
}

async function main() {
  await fs.mkdir(SHOTS, { recursive: true })
  const browser = await getBrowser()
  let failed = 0
  try {
    const context = browser.contexts()[0]
    for (const width of [320, 1280]) {
      const check = (name, ok) => {
        console.log(`${ok ? 'ok' : 'FAIL'} ${width}px ${name}`)
        if (!ok) failed++
      }
      if (!reviewOnly && !catalogOnly) {
        for (const view of ['Docs', 'Search', 'Trash']) {
          try { await stalePage(context, width, view, check) } catch (error) { check(error.message, false) }
        }
        for (const firstFails of [false, true]) {
          try { await queue(context, width, firstFails, check) } catch (error) { check(error.message, false) }
        }
      }
      const reviewCases = catalogOnly ? [] : [
        () => searchClearsActions(context, width, 'selection', check),
        () => retryFeedback(context, width, check),
        () => undoKeepsRows(context, width, 'preview', check),
        () => undoKeepsRows(context, width, 'viewer', check),
      ]
      if (!catalogOnly && width === 1280) reviewCases.push(() => searchClearsActions(context, width, 'preview', check))
      for (const scenario of catalogCases) {
        for (const listBeforeSave of [true, false]) reviewCases.push(() => lateMutation(context, width, scenario, listBeforeSave, check))
      }
      for (const exercise of reviewCases) {
        try { await exercise() } catch (error) { check(error.message, false) }
      }
    }
  } finally {
    await browser.close()
  }
  if (failed) process.exitCode = 1
}

main().catch(error => { console.error(error); process.exitCode = 1 })
