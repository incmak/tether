const assert = require('node:assert/strict')
const { existsSync, readFileSync } = require('node:fs')
const path = require('node:path')
const { test } = require('node:test')
const esbuild = require('esbuild')
const { getBrowser } = require('./browser_test_helper.cjs')

const entry = `
import { createRoot } from 'react-dom/client'
import { request } from './api'
import { Live } from './Live'

const root = createRoot(document.getElementById('root'))
root.render(
  <Live api={request} panes={[]} sessions={[]} visibleSidebarTab={() => true}
    home={{ needs: [], working: [], done: [] }} attention={{ asks: [], count: 0, done: [] }}
    commands={[]} acts onShowPane={() => null} onShowSession={() => ({})} onClose={() => {}} />
)
window.unmountLive = () => root.unmount()
`
const mocks = {
  '@pipecat-ai/client-js': `
    export class PipecatClient {
      constructor({ callbacks }) { window.fridayCallbacks = callbacks }
      async initDevices() {}
      async connect() {}
      async disconnect() {}
      registerFunctionCallHandler() {}
      sendClientMessage() {}
    }
  `,
  '@pipecat-ai/small-webrtc-transport': 'export class SmallWebRTCTransport {}',
  './deviceVoice': 'export class DeviceVoice { async open() {} close() {} }',
}
const origin = 'http://fixture.invalid'
const css = readFileSync(path.join(__dirname, 'src', 'Live.css'), 'utf8')

async function exercise(browser, code, width, reducedMotion) {
  const context = await browser.newContext({ viewport: { width, height: 844 }, serviceWorkers: 'block', reducedMotion })
  try {
    const page = await context.newPage()
    page.setDefaultTimeout(5000)
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.route('**/*', route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      switch (url.pathname) {
        case '/': return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="root"></div>' })
        case '/mobile/api/live/agent': return route.fulfill({ json: { ok: true } })
        case '/mobile/api/friday-notes': return route.fulfill({ json: { topics: [] } })
        default: return route.fulfill({ status: 404 })
      }
    })
    await page.goto(origin)
    await page.addStyleTag({ content: css })
    await page.addScriptTag({ content: code })
    await page.locator('.live[data-phase="listening"]').waitFor()

    const levels = await page.evaluate(async () => {
      const canvas = document.querySelector('.live canvas')
      const context = canvas.getContext('2d')
      const afterFiveFrames = () => new Promise(resolve => {
        let frames = 0
        function tick() {
          if (++frames === 5) resolve()
          else requestAnimationFrame(tick)
        }
        requestAnimationFrame(tick)
      })
      const centerAlpha = () => context.getImageData(
        Math.floor(canvas.width / 2), Math.floor(canvas.height / 2), 1, 1,
      ).data[3]

      window.fridayCallbacks.onLocalAudioLevel(undefined)
      await afterFiveFrames()
      const afterUndefined = centerAlpha()
      window.fridayCallbacks.onLocalAudioLevel('0.300000')
      await afterFiveFrames()
      return { afterUndefined, afterNumericString: centerAlpha() }
    })
    assert.deepEqual(errors, [], `No page errors after level samples. Canvas center alpha: ${JSON.stringify(levels)}`)
    assert.ok(levels.afterUndefined > 0, 'The orb draws after an undefined level')
    assert.ok(levels.afterNumericString > 0, 'The orb draws after the next numeric string')

    // One frame that throws for another reason must not stop the loop, and unmount must cancel the queued frame.
    const recovery = await page.evaluate(async () => {
      const canvas = document.querySelector('.live canvas')
      const context = canvas.getContext('2d')
      const frames = count => new Promise(resolve => {
        let seen = 0
        const tick = () => { if (++seen === count) resolve(); else requestAnimationFrame(tick) }
        requestAnimationFrame(tick)
      })
      let draws = 0
      const clear = context.clearRect
      context.clearRect = function (...args) { draws++; return clear.apply(this, args) }
      const gradient = context.createRadialGradient
      let thrown
      const failed = new Promise(resolve => { thrown = resolve })
      context.createRadialGradient = function () {
        context.createRadialGradient = gradient
        thrown()
        throw new Error('B563 injected draw failure')
      }
      await failed
      const atThrow = draws
      await frames(5)
      context.clearRect(0, 0, canvas.width, canvas.height)
      draws--
      await frames(2)
      const alpha = context.getImageData(Math.floor(canvas.width / 2), Math.floor(canvas.height / 2), 1, 1).data[3]
      const afterThrow = draws - atThrow
      window.unmountLive()
      const atUnmount = draws
      await frames(5)
      return { afterThrow, alpha, afterUnmount: draws - atUnmount }
    })
    assert.deepEqual(errors, ['B563 injected draw failure'], 'Only the injected failure is reported')
    assert.ok(recovery.afterThrow >= 5, `The loop keeps drawing after a frame throws: ${JSON.stringify(recovery)}`)
    assert.ok(recovery.alpha > 0, 'The orb is drawn again after the failed frame')
    assert.equal(recovery.afterUnmount, 0, 'Unmount cancels the queued frame')
  } finally {
    await context.close()
  }
}

test('Live keeps drawing through an undefined Friday level', async t => {
  const { outputFiles: [code] } = await esbuild.build({
    stdin: { contents: entry, sourcefile: 'live-orb-harness.tsx', loader: 'tsx', resolveDir: path.join(__dirname, 'src') },
    bundle: true, write: false, format: 'iife', jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"production"' },
    loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty' },
    plugins: [{
      name: 'mock-friday-transport',
      setup(build) {
        build.onResolve({ filter: /^(?:@pipecat-ai\/(?:client-js|small-webrtc-transport)|\.\/deviceVoice)$/ },
          args => ({ path: args.path, namespace: 'friday-fixture' }))
        // Resolve the exact case for pairs such as reminders.ts and Reminders.tsx.
        build.onResolve({ filter: /^\.\.?\// }, ({ resolveDir, path: name }) => {
          const source = ['.ts', '.tsx'].map(ext => path.resolve(resolveDir, name + ext)).find(existsSync)
          if (source) return { path: source }
        })
        build.onLoad({ filter: /.*/, namespace: 'friday-fixture' }, args => ({ contents: mocks[args.path] }))
      },
    }],
  })
  const browser = await getBrowser()
  try {
    for (const width of [320, 1280]) {
      for (const reducedMotion of [undefined, 'reduce']) {
        await t.test(`${width}px, ${reducedMotion ?? 'default'} motion`, () =>
          exercise(browser, code.text, width, reducedMotion))
      }
    }
  } finally {
    await browser.close()
  }
})
