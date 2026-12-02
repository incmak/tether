const assert = require('node:assert/strict')

const presets = [
  { id: 'desktop', label: 'Desktop', width: 1280, height: 800, touch: false },
  { id: 'pixel', label: 'Pixel 8', width: 412, height: 915, touch: true },
  { id: 'iphone', label: 'iPhone 15', width: 393, height: 852, touch: true },
  { id: 'tablet', label: 'iPad Air', width: 820, height: 1180, touch: true },
]
const live = '/browser/live/display-fixture/'
const panels = ['.browser-sheet[open] .browser-panel', 'section.panel[aria-label="Browser"] .browser-panel:visible']
const deviceSelector = '.browser-bar button[aria-label^="Device:"]'
const menuSelector = '.browser-menu.end:has([aria-label="Picture"])'
const dockedMenuMin = 220

async function checkDisplayWords(menu) {
  const splitWords = await menu.locator('button > span').evaluateAll(labels => {
    const split = new Set()
    for (const label of labels) {
      const walker = document.createTreeWalker(label, NodeFilter.SHOW_TEXT)
      const range = document.createRange()
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        for (const word of node.textContent.matchAll(/\S+/g)) {
          range.setStart(node, word.index)
          range.setEnd(node, word.index + word[0].length)
          if (range.getClientRects().length > 1) split.add(word[0])
        }
      }
    }
    return [...split]
  })
  assert.deepEqual(splitWords, [], 'Display menu must wrap between words')
  assert(await menu.evaluate(box => box.scrollWidth <= box.clientWidth + 1), 'Display menu must fit without horizontal scroll')
}

async function checkDisplayBounds(menu, minWidth = 0) {
  const { width, inViewport, clipped } = await menu.evaluate(box => {
    const menuRect = box.getBoundingClientRect()
    const viewport = { left: 0, top: 0, right: innerWidth, bottom: innerHeight }
    const contains = (outer, inner) => inner.left >= outer.left && inner.right <= outer.right
      && inner.top >= outer.top && inner.bottom <= outer.bottom
    const clipped = [...box.querySelectorAll('[role="menuitemradio"]')].filter(row => {
      const bounds = row.getBoundingClientRect()
      return !contains(menuRect, bounds) || !contains(viewport, bounds)
    }).map(row => row.textContent.trim())
    return { width: menuRect.width, inViewport: contains(viewport, menuRect), clipped }
  })
  assert(width >= minWidth, `Display menu must be at least ${minWidth} px wide (was ${Math.round(width)} px)`)
  assert(inViewport, 'Display menu must stay inside the viewport')
  assert.deepEqual(clipped, [], 'Every Display option must fit inside the menu and the viewport')
}

async function checkNarrowDock(page, panel, menu, trigger) {
  const divider = page.getByRole('separator', { name: 'Resize the panel column', exact: true })
  await page.keyboard.press('Escape')
  await menu.waitFor({ state: 'hidden' })
  await divider.press('Shift+ArrowRight')
  await divider.press('Shift+ArrowRight')
  await trigger.press('Enter')
  const width = await panel.evaluate(box => box.offsetWidth)
  assert(width < dockedMenuMin, `Resize must exercise a narrow dock (was ${width} px)`)
  assert.equal(await page.evaluate(() => innerWidth), 1280)
  await checkDisplayBounds(menu, dockedMenuMin)
  await checkDisplayWords(menu)

  // Move the dock by the same amount on both edges while the menu stays open.
  const offset = 24
  const left = await menu.evaluate(box => box.getBoundingClientRect().left)
  await panel.evaluate((box, px) => { box.style.translate = `${px}px` }, offset)
  assert.equal(await panel.evaluate(box => box.offsetWidth), width)
  await page.waitForFunction(({ selector, expected }) => {
    const box = document.querySelector(selector)
    return box && Math.abs(box.getBoundingClientRect().left - expected) < 1
  }, { selector: menuSelector, expected: left + offset }, { timeout: 3000 }).catch(cause => {
    throw new Error('Display menu must follow a dock that moves without resizing', { cause })
  })
  await panel.evaluate(box => box.style.removeProperty('translate'))

  await page.keyboard.press('Escape')
  await divider.press('Enter')
  await trigger.press('Enter')
}

async function openDockedBrowser(page) {
  const railPanels = page.getByRole('navigation', { name: 'Tether', exact: true })
    .getByRole('button', { name: /^Panels(?:,|$)/ })
  const toolbarBrowser = page.getByRole('group', { name: 'Panels', exact: true })
    .getByRole('button', { name: 'Browser', exact: true })
  await railPanels.or(toolbarBrowser).first().waitFor({ state: 'visible' })

  // Older baseline builds have a toolbar instead of the rail's Panels popover.
  const popover = await railPanels.isVisible() ? page.getByRole('dialog', { name: 'Panels', exact: true }) : null
  if (popover) await railPanels.click()
  const toggle = popover ? popover.getByRole('button', { name: 'Browser', exact: true }) : toolbarBrowser
  if (await toggle.getAttribute('aria-pressed') !== 'true') await toggle.click()
  if (popover) {
    await page.keyboard.press('Escape')
    await popover.waitFor({ state: 'hidden' })
  }
}

function displaySurfaces({ before = false } = {}) {
  const surfaces = {}
  for (const [state, label] of [['whole-window', 'Whole Chrome window'], ['watch-only', 'Watch-only agent tab']]) {
    for (const theme of ['light', 'dark']) {
      const whole = state === 'whole-window'
      const which = whole ? 'signed' : 'test'
      const tab = {
        ...presets[0], id: 'display-fixture', preset: 'desktop',
        title: 'Browser preview', url: 'http://localhost/preview/',
        mode: whole ? 'saved' : 'agent', ...(whole ? {} : { controller: 'agent' }),
      }
      async function prepare(page, ctx) {
        let windowView = false
        await page.route('**/mobile/api/browser/tabs*', route => route.fulfill({ json: {
          tabs: [tab], presets, live, live_port: Number(new URL(ctx.url).port), live_run: tab.id, window_view: windowView,
          browsers: [{ id: 'test', available: true }, { id: 'signed', available: true }],
        } }))
        await page.route('**/mobile/api/browser/show', route => route.fulfill({ json: { ok: true } }))
        await page.route('**/mobile/api/browser/bookmarks*', route => route.fulfill({ json: { bookmarks: [] } }))
        await page.route('**/mobile/api/browser/window-view', route => {
          windowView = route.request().postDataJSON().enabled
          return route.fulfill({ json: { window_view: windowView } })
        })
        await page.route(`**${live}`, route => route.fulfill({
          contentType: 'text/html', body: '<!doctype html><title>Browser preview</title><style>body{margin:24px;font:16px system-ui}</style><h1>Browser preview</h1>',
        }))
      }
      surfaces[`browser-display-${state}-${theme}`] = {
        about: `${label} Display menu in ${theme} mode`,
        landmark: panels.map(panel => `${panel} ${before ? deviceSelector : menuSelector}`).join(', '),
        expect: { 'browser/tabs': 200, ...(whole ? { 'browser/window-view': 200 } : {}) },
        prepare: before ? undefined : prepare,
        async open(page, ctx) {
          // The origin/main baseline driver opens recipes without the pre-navigation hook.
          if (before) await prepare(page, ctx)
          await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: theme })
          await page.evaluate(({ which, theme }) => {
            document.documentElement.dataset.theme = theme
            window.VideoDecoder = class { static async isConfigSupported() { return { supported: true } } }
            localStorage.setItem('tether-browser-which', which)
          }, { which, theme })
          if (ctx.phone) {
            await page.evaluate(detail => window.dispatchEvent(new CustomEvent('tether-browser-watch', { detail })),
              { tab: tab.id, browser: which, pane: ctx.pane })
          } else {
            await openDockedBrowser(page)
          }
          const panel = page.locator(panels[ctx.phone ? 0 : 1])
          const browser = panel.getByRole('button', { name: /^Browser:/ })
          const label = whole ? 'Signed in' : 'Test'
          if (await browser.getAttribute('aria-label') !== `Browser: ${label}`) {
            await browser.click()
            await panel.getByRole('menuitemradio', { name: new RegExp(`^${label} browser`) }).click()
          }
          await panel.getByRole('button', { name: `Browser: ${label}`, exact: true }).waitFor({ state: 'visible' })
          if (whole) {
            await panel.getByRole('button', { name: 'Show the whole Chrome window' }).click()
            await panel.getByRole('button', { name: 'Show the whole Chrome window', pressed: true }).waitFor()
          } else {
            await panel.locator('.browser-agent').getByText(/uses this tab\. You watch\./).waitFor()
          }
          await panel.frameLocator('.browser-live').getByRole('heading', { name: 'Browser preview' }).waitFor()
          if (before) {
            assert(await panel.getByRole('button', { name: 'Device: Desktop' }).isDisabled())
          } else {
            await panel.getByRole('button', { name: 'Display: Desktop · Sharp text' }).press('Enter')
          }
        },
        async ready(page, ctx) {
          if (before) return
          const panel = page.locator(panels[ctx.phone ? 0 : 1])
          const menu = panel.locator(menuSelector)
          const picture = menu.getByRole('group', { name: 'Picture' })
          await picture.getByText('Less work for this device', { exact: true }).waitFor()
          assert.equal(await menu.getByRole('menuitemradio', { disabled: true }).count(), presets.length)
          assert.equal(await picture.getByRole('menuitemradio', { disabled: false }).count(), 3)
          assert.equal(await picture.getByRole('menuitemradio', { disabled: true }).count(), 0)
          await checkDisplayBounds(menu)
          await checkDisplayWords(menu)
          const sharp = picture.getByRole('menuitemradio', { name: /^Sharp text/ })
          const low = picture.getByRole('menuitemradio', { name: /^Low data/ })
          const trigger = panel.getByRole('button', { name: /^Display:/ })
          assert(await sharp.evaluate(item => item === document.activeElement), 'focus the current picture option on open')
          await page.keyboard.press('End')
          assert(await low.evaluate(item => item === document.activeElement), 'End reaches the last picture option')
          await page.keyboard.press('Escape')
          await menu.waitFor({ state: 'hidden' })
          assert(await trigger.evaluate(button => button === document.activeElement), 'Escape returns focus to Display')
          await trigger.press('Enter')
          await low.click()
          await menu.waitFor({ state: 'hidden' })
          await panel.getByRole('button', { name: 'Display: Desktop · Low data' }).press('Enter')
          assert.equal(await low.getAttribute('aria-checked'), 'true')
          await sharp.press('Enter')
          await panel.getByRole('button', { name: 'Display: Desktop · Sharp text' }).press('Enter')
          if (!ctx.phone && ctx.width === 1280) await checkNarrowDock(page, panel, menu, trigger)
          await page.mouse.move(1, 1)
        },
      }
    }
  }
  return surfaces
}

module.exports = { displaySurfaces }
