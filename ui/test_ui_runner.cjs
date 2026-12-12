const assert = require('node:assert/strict')
const { spawn, spawnSync } = require('node:child_process')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { setTimeout: delay } = require('node:timers/promises')

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tether-ui-runner-'))
try {
  const runner = path.join(dir, 'run_ui_tests.cjs')
  fs.copyFileSync(path.join(__dirname, 'run_ui_tests.cjs'), runner)
  fs.writeFileSync(path.join(dir, 'browser_test_helper.cjs'), '')
  fs.writeFileSync(path.join(dir, 'test_unit.cjs'), 'console.log("unit file ran")')

  const wrappers = ['test_browser_live_view.cjs', 'test_responsive_tools_ui.cjs', 'test_extension_search.cjs']
  const browserFiles = ['test_cold_load.cjs', 'test_responsive_files_ui.cjs', 'test_new_browser.cjs', ...wrappers]
  for (const name of browserFiles) {
    const header = wrappers.includes(name)
      ? fs.readFileSync(path.join(__dirname, name), 'utf8').split(/\r?\n/, 1)[0]
      : `const { ${'getBrowser'} } = require('./browser_test_helper.cjs')`
    fs.writeFileSync(path.join(dir, name), `${header}
      const assert = require('node:assert/strict')
      assert.equal(process.env.TETHER_CDP_URL, '')
      assert.equal(process.env.MOBILE_TMUX_CONFIG, process.env.SHOTS)
      console.log('out ${name}')
      console.error('err ${name}')
      process.exitCode = ${name === 'test_responsive_files_ui.cjs' ? 7 : 0}
    `)
  }

  const shots = path.join(dir, 'shots')
  const result = spawnSync(process.execPath, [runner, '--browser', '--parallel'], {
    cwd: dir, env: { ...process.env, SHOTS: shots, TETHER_CDP_URL: 'unused' }, encoding: 'utf8', timeout: 10_000,
  })
  assert.ifError(result.error)
  assert.equal(result.status, 1, result.stderr)
  assert.deepEqual([...result.stdout.matchAll(/^=== (.+) ===$/gm)].map(match => match[1]).sort(), browserFiles.slice().sort())
  assert.equal(result.stdout.match(/^=== (.+) ===$/m)[1], 'test_cold_load.cjs')
  const run = fs.readdirSync(shots)[0]
  for (const name of browserFiles) {
    const output = `out ${name}\nerr ${name}\n`
    assert.ok(result.stdout.includes(`=== ${name} ===\n${output}`), result.stdout)
    assert.equal(fs.readFileSync(path.join(shots, run, path.basename(name, '.cjs'), 'test.log'), 'utf8'), output)
  }
  assert.ok(result.stdout.endsWith('FAIL test_responsive_files_ui.cjs: exit 7\n\nUI tests: 5 passed, 1 failed, 6 total\n'), result.stdout)

  const unit = spawnSync(process.execPath, [runner, '--unit'], { cwd: dir, encoding: 'utf8', timeout: 10_000 })
  assert.ifError(unit.error)
  assert.equal(unit.status, 0, unit.stdout + unit.stderr)
  assert.deepEqual([...unit.stdout.matchAll(/^=== (.+) ===$/gm)].map(match => match[1]), ['test_unit.cjs'])
  assert.ok(unit.stdout.includes('unit file ran'))

  // Sharding runs every browser file in exact-once union across shards and rejects invalid specs.
  const checkShards = spawnSync(process.execPath, [runner, '--browser', '--check-shards', '3'], { cwd: dir, encoding: 'utf8', timeout: 10_000 })
  assert.ifError(checkShards.error)
  assert.equal(checkShards.status, 0, checkShards.stdout + checkShards.stderr)
  assert.ok(checkShards.stdout.includes(`(total ${browserFiles.length})`), checkShards.stdout)
  const seen = []
  for (let i = 1; i <= 3; i++) {
    const sharded = spawnSync(process.execPath, [runner, '--browser', '--parallel', '--shard', `${i}/3`], {
      cwd: dir, env: { ...process.env, SHOTS: path.join(dir, `shard-${i}`), TETHER_CDP_URL: 'unused' }, encoding: 'utf8', timeout: 10_000,
    })
    assert.ifError(sharded.error)
    const ran = [...sharded.stdout.matchAll(/^=== (.+) ===$/gm)].map(match => match[1])
    assert.equal(sharded.status, ran.includes('test_responsive_files_ui.cjs') ? 1 : 0, sharded.stdout + sharded.stderr)
    seen.push(...ran)
  }
  assert.deepEqual(seen.slice().sort(), browserFiles.slice().sort())
  assert.equal(new Set(seen).size, browserFiles.length)
  for (const bad of [['--shard', '0/3'], ['--shard', '4/3'], ['--shard', 'bad'], ['--check-shards', '0']]) {
    const invalid = spawnSync(process.execPath, [runner, '--browser', ...bad], { cwd: dir, encoding: 'utf8', timeout: 10_000 })
    assert.equal(invalid.status, 1, `expected failure for ${bad.join(' ')}`)
  }
  console.log('UI runner preserves selection, isolation, grouped output, sharding and failure status')
} finally {
  fs.rmSync(dir, { recursive: true, force: true })
}

async function poll(check, message) {
  const deadline = performance.now() + 30_000
  while (!check()) {
    assert.ok(performance.now() < deadline, message)
    await delay(20)
  }
}

function pidGone(pid) {
  try {
    process.kill(pid, 0)
  } catch (error) {
    if (error.code === 'ESRCH') return true
    throw error
  }
  if (process.platform !== 'linux') return false
  try {
    const stat = fs.readFileSync(`/proc/${pid}/stat`, 'utf8')
    return stat[stat.lastIndexOf(')') + 2] === 'Z'
  } catch (error) {
    if (error.code === 'ENOENT') return true
    throw error
  }
}

async function checkTimeouts() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tether-ui-runner-timeout-'))
  const runner = path.join(dir, 'run_ui_tests.cjs')
  const pidNames = ['trap', 'parent', 'grandchild']
  let pidDir
  function prepareRun(name) {
    pidDir = path.join(dir, name)
    fs.mkdirSync(pidDir)
    return { ...process.env, SHOTS: path.join(pidDir, 'shots'), UI_TEST_PID_DIR: pidDir }
  }
  function readPid(name) {
    const file = path.join(pidDir, `${name}.pid`)
    if (!fs.existsSync(file)) return
    const pid = Number(fs.readFileSync(file, 'utf8'))
    assert.ok(Number.isSafeInteger(pid) && pid > 0, `Invalid PID in ${file}`)
    return pid
  }
  async function checkPidsGone() {
    const pids = pidNames.map(name => {
      const pid = readPid(name)
      assert.ok(pid, `Missing ${name} PID in ${pidDir}`)
      return pid
    })
    await poll(() => pids.every(pidGone), `Fixture processes still alive: ${pids.join(', ')}`)
  }

  try {
    fs.copyFileSync(path.join(__dirname, 'run_ui_tests.cjs'), runner)
    const fixture = `// @browser-test
      const fs = require('node:fs')
      const path = require('node:path')
      function recordPid(name, pid) {
        const file = path.join(process.env.UI_TEST_PID_DIR, name + '.pid')
        fs.writeFileSync(file + '.tmp', String(pid))
        fs.renameSync(file + '.tmp', file)
      }
    `
    fs.writeFileSync(path.join(dir, 'test_trap_ui.cjs'), `${fixture}
      process.on('SIGTERM', () => console.log('got SIGTERM'))
      setInterval(() => {}, 1000)
      recordPid('trap', process.pid)
    `)
    fs.writeFileSync(path.join(dir, 'test_grandchild_ui.cjs'), `${fixture}
      const { spawn } = require('node:child_process')
      recordPid('parent', process.pid)
      const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' })
      recordPid('grandchild', child.pid)
      setInterval(() => {}, 1000)
    `)

    for (const options of [['--parallel'], []]) {
      const env = { ...prepareRun(options.length ? 'parallel' : 'serial'), UI_TEST_FILE_TIMEOUT_MS: '3000', UI_TEST_KILL_GRACE_MS: '1000' }
      const log = path.join(pidDir, 'runner.log')
      // Use a file so a leaked child cannot hold the outer runner's output pipe open.
      const fd = fs.openSync(log, 'w')
      let result
      try {
        result = spawnSync(process.execPath, [runner, '--browser', ...options], {
          cwd: dir, env, stdio: ['ignore', fd, fd], timeout: 10_000, killSignal: 'SIGKILL',
        })
      } finally {
        fs.closeSync(fd)
      }
      const output = fs.readFileSync(log, 'utf8')
      assert.ifError(result.error)
      assert.equal(result.status, 1, output)
      for (const file of ['test_trap_ui.cjs', 'test_grandchild_ui.cjs']) {
        assert.ok(output.includes(`FAIL ${file}: timed out after 3 s\n`), output)
      }
      assert.ok(output.endsWith('UI tests: 0 passed, 2 failed, 2 total\n'), output)
      await checkPidsGone()
    }

    const env = { ...prepareRun('cancel'), UI_TEST_FILE_TIMEOUT_MS: '', UI_TEST_KILL_GRACE_MS: '' }
    // Exercise two live groups even on a one-CPU host.
    const preload = path.join(pidDir, 'two-workers.cjs')
    fs.writeFileSync(preload, "require('node:os').availableParallelism = () => 2\n")
    const child = spawn(process.execPath, ['--require', preload, runner, '--browser', '--parallel'], {
      cwd: dir, env, detached: true, stdio: 'ignore',
    })
    let spawnError
    child.once('error', error => { spawnError = error })
    const exited = () => child.exitCode !== null || child.signalCode !== null
    try {
      await poll(() => {
        assert.ifError(spawnError)
        return pidNames.every(readPid)
      }, 'Both fixture groups did not start')
      assert.ok(child.kill('SIGTERM'))
      await poll(exited, 'Runner did not exit after SIGTERM')
      assert.equal(child.exitCode, 143)
      await checkPidsGone()
    } finally {
      if (child.pid && !exited()) {
        child.kill('SIGKILL')
        await poll(exited, 'Runner cleanup did not finish')
      }
    }
    console.log('UI runner limits file runtime and cleans up process groups on timeout or cancellation')
  } finally {
    if (pidDir) {
      for (const name of pidNames) {
        const pid = readPid(name)
        if (pid && !pidGone(pid)) {
          try {
            process.kill(pid, 'SIGKILL')
          } catch (error) {
            if (error.code !== 'ESRCH') throw error
          }
        }
      }
    }
    fs.rmSync(dir, { recursive: true, force: true })
  }
}

checkTimeouts().catch(error => { console.error(error); process.exitCode = 1 })
