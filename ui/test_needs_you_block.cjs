const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const mod = {}
runInNewContext(
  ts.transpileModule(readFileSync('src/needsYouBlock.ts', 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText,
  { exports: mod },
)
const { parseNeedsYou, formatNeedsYouReply, parseShortcutPicks, mergeNeedsYouDraft } = mod
const plain = value => value && JSON.parse(JSON.stringify(value))

// 1. Standard multi-item reply with A/B, (recommended), Next shortcut, and Needs you: yes
const multi = `The only news is an automatic notice.

What I need from you:

1. TASK-1412 (Auto Tag makes invalid axis/member pairs):
   - A (recommended): continue. I fix the 2 docs findings and merge \`dev\`.
   - B: pause. Changes stay uncommitted.

2. The release date (R26):
   - A (recommended): drop the date until the track resumes.
   - B: set a new date. Tell me the date.

Next: continue TASK-1412 and drop the old release date? Reply 1A 2A.

Needs you: yes`

const parsed = parseNeedsYou(multi)
assert(parsed)
assert.equal(parsed.before, 'The only news is an automatic notice.')
assert.equal(parsed.heading, 'What I need from you')
assert.equal(parsed.items.length, 2)
assert.equal(parsed.items[0].num, '1')
assert.equal(parsed.items[0].lead, 'TASK-1412 (Auto Tag makes invalid axis/member pairs):')
assert.equal(parsed.items[0].options.length, 2)
assert.deepEqual(plain(parsed.items[0].options[0]), {
  letter: 'A',
  code: '1A',
  recommended: true,
  text: 'continue. I fix the 2 docs findings and merge `dev`.',
})
assert.deepEqual(plain(parsed.items[0].options[1]), {
  letter: 'B',
  code: '1B',
  recommended: false,
  text: 'pause. Changes stay uncommitted.',
})
assert.equal(parsed.next, 'continue TASK-1412 and drop the old release date? Reply 1A 2A.')
assert.equal(parsed.shortcut, '1A 2A')

// 2. Formatting and shortcut pick mapping
assert.equal(formatNeedsYouReply(parsed.items, { 1: '1A', 2: '2B' }), '1A 2B')
assert.equal(formatNeedsYouReply(parsed.items, { 1: null, 2: '2A' }), '2A')
assert.deepEqual(plain(parseShortcutPicks('1A 2A', parsed.items)), { 1: '1A', 2: '2A' })

// 3. Never highlight "Needs you: no"
assert.equal(parseNeedsYou('What I need from you:\n1. Nothing.\n\nNeeds you: no'), null)

// 4. Ignore "What I need from you:" inside fenced code blocks
assert.equal(parseNeedsYou('Example:\n```\nWhat I need from you:\n1. Foo\n```\nDone.'), null)

// 5. Markdown heading, bold option labels, Urgent line, and derived recommended shortcut
const bold = `Summary line.

### **What I need from you:**
1. Deploy target
   * **A (recommended):** staging first
   * **B:** production directly

**Next:** deploy to staging first?
Urgent: staging deploy blocks release today.
**Needs you: yes**`

const parsedBold = parseNeedsYou(bold)
assert(parsedBold)
assert.equal(parsedBold.before, 'Summary line.')
assert.equal(parsedBold.items.length, 1)
assert.equal(parsedBold.items[0].options[0].recommended, true)
assert.equal(parsedBold.items[0].options[0].text, 'staging first')
assert.equal(parsedBold.urgent, 'staging deploy blocks release today.')
assert.equal(parsedBold.next, 'deploy to staging first?')
assert.equal(parsedBold.shortcut, '1A')

// 6. Plain action items without A/B choices still highlight cleanly
const plainItems = `Done checking.

What I need from you:
1. Approve the SSO login in the browser.
2. Confirm the billing email.

Needs you: yes`

const parsedPlain = parseNeedsYou(plainItems)
assert(parsedPlain)
assert.equal(parsedPlain.items.length, 2)
assert.equal(parsedPlain.items[0].options.length, 0)
assert.equal(parsedPlain.shortcut, undefined)

// 7. Dash separator and trailing (recommended)
const dashAndTrail = `What I need from you:
1. Rollout:
   - **A (recommended)** — staging first
   - **B** — production now
2. Smoke test:
   - A: run live canary (recommended)
   - B: skip

Needs you: yes`

const parsedDash = parseNeedsYou(dashAndTrail)
assert(parsedDash)
assert.equal(parsedDash.items[0].options[0].recommended, true)
assert.equal(parsedDash.items[0].options[0].text, 'staging first')
assert.equal(parsedDash.items[0].options[1].text, 'production now')
assert.equal(parsedDash.items[1].options[0].recommended, true)
assert.equal(parsedDash.items[1].options[0].text, 'run live canary')
assert.equal(parsedDash.shortcut, '1A 2A')

// 8. Draft preservation when picking, changing, and unpicking choices
assert.equal(mergeNeedsYouDraft('', '', '1A'), '1A')
assert.equal(mergeNeedsYouDraft('my own note for the agent', '', '1A'), '1A\nmy own note for the agent')
assert.equal(mergeNeedsYouDraft('1A\nmy own note for the agent', '1A', '1A 2B'), '1A 2B\nmy own note for the agent')
assert.equal(mergeNeedsYouDraft('1A 2B\nmy own note for the agent', '1A 2B', '1A 2A'), '1A 2A\nmy own note for the agent')
assert.equal(mergeNeedsYouDraft('1A\nmy own note for the agent', '1A', ''), 'my own note for the agent')
assert.equal(mergeNeedsYouDraft('1A please check', '1A', '1A 2B'), '1A 2B please check')
assert.equal(mergeNeedsYouDraft('1A please check', '1A', ''), 'please check')

console.log('test_needs_you_block: ok')
