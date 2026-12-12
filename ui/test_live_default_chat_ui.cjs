// Exercise the real Live header and picker as the pane list changes.
const assert = require('node:assert/strict')
const { existsSync, readFileSync } = require('node:fs')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser } = require('./browser_test_helper.cjs')

const src = path.join(__dirname, 'src')
const theme = readFileSync(path.join(src, 'index.css'), 'utf8').replace(/^@import .*;$/gm, '')
const origin = 'http://fixture.invalid'
const header = '.live-target b'
const entry = `
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'
import { request } from './api'
import { Live } from './Live'

const root = createRoot(document.getElementById('root'))
window.updatePanes = props => flushSync(() => root.render(
  <Live api={request} sessions={[]} visibleSidebarTab={() => true}
    home={{ needs: [], working: [], done: [] }} {...props} attention={{ asks: [], count: 0, done: [] }}
    commands={[]} acts onShowPane={() => null} onShowSession={() => ({})} onClose={() => {}} />
))
`
const mocks = {
  '@pipecat-ai/client-js': `
    export class PipecatClient {
      constructor({ transport }) { this.transport = transport }
      async initDevices() {}
      async connect() { this.transport.dc = { readyState: 'open' } }
      async disconnect() {}
      registerFunctionCallHandler() {}
      sendClientMessage() {}
    }
  `,
  '@pipecat-ai/small-webrtc-transport': 'export class SmallWebRTCTransport {}',
  './deviceVoice': 'export class DeviceVoice { async open() {} close() {} stop() {} }',
}
const claude = {
  id: '%41', pane_name: 'Claude tab', tmux_session: '$1', label: 'example:0.1', agent: 'claude',
  dir: '/srv/example', state: 'Idle', thread: 'claude-thread', writable: true,
}
const codex = { ...claude, id: '%42', pane_name: 'Codex tab', agent: 'codex', thread: 'codex-thread' }
const shell = { ...claude, id: '%43', pane_name: 'Shell', agent: 'shell', thread: undefined }

async function expectHeader(page, expected) {
  try {
    await page.waitForFunction(({ header, expected }) => document.querySelector(header)?.textContent === expected,
      { header, expected }, { timeout: 3000 })
  } catch (error) {
    if (error.name !== 'TimeoutError') throw error
    assert.equal(await page.locator(header).textContent(), expected, 'Live header text')
  }
  assert.ok(await page.locator(header).isVisible(), 'The header label is visible')
}

const cases = [
  ['1. loading then Claude', async (page, update) => {
    await update({ panes: [], chatsLoading: true })
    await expectHeader(page, 'Loading chats…')
    const choose = page.getByRole('button', { name: 'Choose chat', exact: true })
    assert.ok(await choose.isVisible())

    const labels = await page.evaluate(async ({ header, claude }) => {
      const labels = []
      const observer = new MutationObserver(records => {
        // A transient label can be replaced before this callback reads the current DOM.
        for (const record of records) {
          if (record.type === 'characterData') labels.push(record.oldValue)
          for (const node of record.removedNodes) labels.push(node.textContent)
        }
        labels.push(document.querySelector(header)?.textContent)
      })
      observer.observe(document.querySelector('.live-target'), {
        subtree: true, childList: true, characterData: true, characterDataOldValue: true,
      })
      window.updatePanes({ panes: [claude], chatsLoading: false })
      await new Promise(requestAnimationFrame)
      observer.disconnect()
      return labels
    }, { header, claude })
    await expectHeader(page, claude.pane_name)
    assert.ok(!labels.includes('No chat'), `Header briefly showed No chat: ${JSON.stringify(labels)}`)

    await page.getByRole('button', { name: /^Choose chat: Claude tab/ }).press('Enter')
    const item = page.locator('.live-popover').getByRole('menuitemradio', { name: /Claude tab/ })
    assert.equal(await item.getAttribute('aria-checked'), 'true')
  }],
  ['2. shell then Codex', async (page, update) => {
    await update({ panes: [shell], selected: shell, chatsLoading: false })
    await expectHeader(page, 'No chat')
    await update({ panes: [shell, codex], selected: shell, chatsLoading: false })
    await expectHeader(page, codex.pane_name)
  }],
  ['3. selected wins', async (page, update) => {
    await update({ panes: [] })
    await update({ panes: [claude, codex], selected: codex })
    await expectHeader(page, codex.pane_name)
  }],
  ['4. latch holds', async (page, update) => {
    await update({ panes: [], chatsLoading: true })
    await update({ panes: [claude], chatsLoading: false })
    await expectHeader(page, claude.pane_name)
    await update({ panes: [codex, claude], selected: codex })
    await expectHeader(page, claude.pane_name)
  }],
  ['5. closed target stays unset', async (page, update) => {
    await update({ panes: [], chatsLoading: true })
    await update({ panes: [claude], chatsLoading: false })
    await expectHeader(page, claude.pane_name)
    await update({ panes: [codex] })
    await expectHeader(page, 'No chat')
  }],
]

async function exercise(browser, code, width, run) {
  const context = await browser.newContext({
    viewport: { width, height: 844 }, serviceWorkers: 'block', reducedMotion: 'reduce',
  })
  try {
    const page = await context.newPage()
    page.setDefaultTimeout(5000)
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
    await page.addStyleTag({ content: theme })
    await page.addStyleTag({ path: path.join(src, 'Live.css') })
    await page.addScriptTag({ content: code })
    await run(page, props => page.evaluate(props => window.updatePanes(props), props))
  } finally {
    await context.close()
  }
}

async function main() {
  const { outputFiles: [code] } = await esbuild.build({
    stdin: { contents: entry, sourcefile: 'live-default-chat-harness.tsx', loader: 'tsx', resolveDir: src },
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
  const browser = await getBrowser({ local: true })
  try {
    for (const width of [320, 1280]) {
      for (const [name, run] of cases) {
        try {
          await exercise(browser, code.text, width, run)
          console.log(`PASS ${name} at ${width}px`)
        } catch (error) {
          console.error(`FAIL ${name} at ${width}px`, error)
          process.exitCode = 1
        }
      }
    }
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
