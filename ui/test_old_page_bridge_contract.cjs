// Exercise the reads in a6761890's AskForm and TaskNeeds against actual server payloads.
const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const path = require('node:path')

const { now, payloads } = JSON.parse(execFileSync('python3', ['-c', `
import json
from test_ask_bridge import StoreTests

case = StoreTests()
try:
    case.setUp()
    print(json.dumps({'now': case.now, 'payloads': case.public_bridge_payloads()}))
finally:
    case.doCleanups()
`], { cwd: path.join(__dirname, '../server'), encoding: 'utf8' }))

for (const kind of ['ask', 'plan', 'permission']) {
  const ask = payloads[kind]
  const labels = ask.questions.map(question => question.options.map(option => option.label))
  assert.equal(labels.length, ask.questions.length)
  assert(ask.questions.length > 0)
  assert.equal(ask.questions.findIndex(question => typeof question.question !== 'string'), -1)
  assert(Number.isFinite(ask.expires))
  assert(Math.max(0, Math.round(Math.max(ask.expires, 0) - now)) > 0)
  if (kind !== 'ask') {
    assert.equal(ask.questions.length, 1)
    assert(!ask.questions[0].multiSelect)
    assert.deepEqual(labels, [[]])
  }
}
console.log('Old AskForm and TaskNeeds can read all three server bridge payloads')
