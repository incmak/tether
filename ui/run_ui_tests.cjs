// Setup, browser discovery, and CI coverage: ../notes/ui-tests-self-contained.md
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { spawn } = require('node:child_process')

const [mode, option, ...extra] = process.argv.slice(2)
const parallel = mode === '--browser' && option === '--parallel'
if (![undefined, '--unit', '--browser'].includes(mode) || (option && !parallel) || extra.length) {
  console.error('Usage: node run_ui_tests.cjs [--unit|--browser [--parallel]]')
  process.exit(1)
}

const tests = fs.readdirSync(__dirname).filter(name => /^test_.*\.cjs$/.test(name)).sort().filter(name => {
  if (!mode) return true
  const source = fs.readFileSync(path.join(__dirname, name), 'utf8')
  // Use the marker when an entry point launches a browser without importing the helper.
  const browser = /^\/\/ @browser-test(?:\r?\n|$)/.test(source)
    || /const\s*\{\s*getBrowser\b[^}]*\}\s*=\s*require\(['"]\.\/browser_test_helper\.cjs['"]\)/.test(source)
  return mode === '--browser' ? browser : !browser
})

function envMilliseconds(name, fallback) {
  const value = Number(process.env[name])
  // setTimeout treats delays above 2^31 - 1 ms as 1 ms.
  return Number.isSafeInteger(value) && value > 0 && value < 2 ** 31 ? value : fallback
}

// Parallel files must end well inside the CI job limit.
const fileTimeout = envMilliseconds('UI_TEST_FILE_TIMEOUT_MS', (parallel ? 5 : 10) * 60 * 1000)
const killGrace = envMilliseconds('UI_TEST_KILL_GRACE_MS', 10 * 1000)
const liveGroups = new Set()
const failures = []

function killGroup(pid, signal) {
  try {
    process.kill(-pid, signal)
  } catch (error) {
    if (error.code !== 'ESRCH') throw error
  }
}

for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) {
  process.on(signal, () => {
    for (const pid of liveGroups) killGroup(pid, 'SIGKILL')
    process.exit(128 + os.constants.signals[signal])
  })
}

function record(test, { status, signal, error, timedOut }) {
  if (timedOut) failures.push(`FAIL ${test}: timed out after ${fileTimeout / 1000} s`)
  else if (status !== 0 || error) failures.push(`FAIL ${test}: ${error?.message || signal || `exit ${status}`}`)
}

function runFile(test, options) {
  const child = spawn(process.execPath, [path.join(__dirname, test)], { ...options, cwd: __dirname, detached: true })
  return new Promise(resolve => {
    let error
    let timedOut = false
    const { pid } = child
    if (pid) liveGroups.add(pid)
    let graceTimer
    const fileTimer = pid && setTimeout(() => {
      timedOut = true
      // Give Playwright time to close the browser and print the failure.
      killGroup(pid, 'SIGTERM')
      graceTimer = setTimeout(() => killGroup(pid, 'SIGKILL'), killGrace)
    }, fileTimeout)
    child.once('error', cause => { error = cause })
    child.once('exit', () => {
      clearTimeout(fileTimer)
      clearTimeout(graceTimer)
      // A timed-out file can exit while its descendants still run.
      if (timedOut) killGroup(pid, 'SIGKILL')
      liveGroups.delete(pid)
    })
    child.once('close', (status, signal) => resolve({ status, signal, error, timedOut }))
  })
}

async function runBuffered(test, artifacts) {
  const shots = path.join(artifacts, path.basename(test, '.cjs'))
  fs.mkdirSync(shots)
  const log = path.join(shots, 'test.log')
  const fd = fs.openSync(log, 'w')
  const start = performance.now()
  let result
  try {
    // A fresh local Chromium profile per process. No worker uses the desktop CDP browser.
    const env = { ...process.env, TETHER_CDP_URL: '', MOBILE_TMUX_CONFIG: shots, SHOTS: shots }
    result = runFile(test, { env, stdio: ['ignore', fd, fd] })
  } finally {
    fs.closeSync(fd)
  }
  const outcome = await result
  const seconds = ((performance.now() - start) / 1000).toFixed(2)
  console.log(`\n=== ${test} ===`)
  process.stdout.write(fs.readFileSync(log))
  console.log(`\n${test}: ${seconds}s`)
  record(test, outcome)
}

async function main() {
  if (parallel && tests.length) {
    const root = path.resolve(process.env.SHOTS || path.join(__dirname, '../.work-notes/ui-browser'))
    fs.mkdirSync(root, { recursive: true })
    const artifacts = fs.mkdtempSync(path.join(root, 'run-'))
    const workers = os.availableParallelism()
    console.log(`Browser UI tests: ${workers} workers. Logs and screenshots: ${artifacts}`)

    // Cold load measures elapsed time against a budget. Give it the same idle runner as before.
    const coldLoad = 'test_cold_load.cjs'
    if (tests.includes(coldLoad)) await runBuffered(coldLoad, artifacts)

    // Start long files first so they do not hold up the end of the queue (B287 timings).
    const slow = ['test_responsive_files_ui.cjs', 'test_responsive_chat_ui.cjs', 'test_responsive_nav_ui.cjs',
      'test_preview_drawer.cjs', 'test_activity_ui.cjs', 'test_host_view_ui.cjs',
      'test_overlay_regression.cjs', 'test_autonomy_ui.cjs', 'test_factory_ui.cjs', 'test_claude_dialog.cjs']
    const queue = [...slow.filter(test => tests.includes(test)), ...tests.filter(test => test !== coldLoad && !slow.includes(test))]
    const runWorker = async () => {
      while (queue.length) await runBuffered(queue.shift(), artifacts)
    }
    await Promise.all(Array.from({ length: Math.min(workers, queue.length) }, runWorker))
  } else {
    for (const test of tests) {
      console.log(`\n=== ${test} ===`)
      record(test, await runFile(test, { stdio: ['ignore', 'inherit', 'inherit'] }))
    }
  }
  for (const failure of failures.sort()) console.log(failure)
  console.log(`\nUI tests: ${tests.length - failures.length} passed, ${failures.length} failed, ${tests.length} total`)
  if (failures.length || !tests.length) process.exitCode = 1
}
main().catch(error => { console.error(error); process.exitCode = 1 })
