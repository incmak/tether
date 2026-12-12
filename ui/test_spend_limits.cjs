// B1250: Settings › Spend limits. The page says ahead when Save asks for the passkey; the rule must match the server's
// roles.route_raises_spend. The spend line never shows $0 when the count is not whole.
const assert = require('node:assert/strict')
const path = require('node:path')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const { buildSync } = require('esbuild')

const { outputFiles } = buildSync({
  entryPoints: [path.join(__dirname, 'src/spendLimits.ts')],
  bundle: true, format: 'iife', globalName: 'spendLimits', write: false,
})
const { raisesSpend, spendText, parseUsd } = runInNewContext(`${outputFiles[0].text}\nspendLimits`, { Intl })

const row = (limit, usd, every_day = null, extra = {}) => ({ name: 'Vertex AI', day: '2026-12-09', usd: 9.37, requests: 3,
  limit, limit_usd: usd, every_day, paused: false, reason: null, unknown: null, ...extra })
const on = usd => ({ limit: true, usd })

test('a raise or turning the limit off asks; a lower limit does not', () => {
  const ten = row(true, 10)
  assert.equal(raisesSpend(ten, on(35), 'today'), true)
  assert.equal(raisesSpend(ten, on(35), 'every-day'), true)
  assert.equal(raisesSpend(ten, { limit: false, usd: 10 }, 'today'), true)
  assert.equal(raisesSpend(ten, on(5), 'today'), false)
  assert.equal(raisesSpend(ten, on(5), 'every-day'), false)
  assert.equal(raisesSpend(row(false, 10), on(10), 'every-day'), false)
})

test('every day is checked against the every-day limit too', () => {
  const raised = row(true, 35, on(10))  // $35 today only, $10 every day
  assert.equal(raisesSpend(raised, on(30), 'today'), false)
  assert.equal(raisesSpend(raised, on(30), 'every-day'), true)
  assert.equal(raisesSpend(raised, on(10), 'every-day'), false)
  const lowered = row(true, 5, on(10))  // $5 today only, $10 every day
  assert.equal(raisesSpend(lowered, on(10), 'every-day'), true)
  assert.equal(raisesSpend(lowered, on(4), 'today'), false)
})

test('the spend line', () => {
  assert.match(spendText(row(true, 10)), /^\$9\.37 of \$10 today$/)
  assert.match(spendText(row(false, 10)), /^\$9\.37 today · no limit$/)
  assert.match(spendText(row(true, 10, null, { unknown: 'no price', usd: 2.5 })), /^At least \$2\.50 of \$10 today$/)
  const unread = spendText(row(true, 10, null, { unknown: 'cannot read', usd: 0 }))
  assert.match(unread, /^Spend not known · limit \$10$/)
  assert.doesNotMatch(unread, /\$0/)
})

test('amounts from $1 to $1,000, to the cent', () => {
  assert.equal(parseUsd('35'), 35)
  assert.equal(parseUsd(' $12.345 '), 12.35)
  assert.equal(parseUsd('1,000'), 1000)
  for (const bad of ['', '0.5', '1001', 'ten', '-5', 'Infinity']) assert.equal(parseUsd(bad), null, bad)
})
