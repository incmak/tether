const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

class ApiError extends Error {
  constructor(status, message) {
    super(message)
    this.status = status
  }
}

const exportsOfAreas = {}
runInNewContext(ts.transpileModule(readFileSync('src/areas.ts', 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS },
}).outputText, { exports: exportsOfAreas, require: () => ({ ApiError, errorText: error => error.message }) })
const { groupOfSession, confirmedGroupOf, assignSessionGroup, assignSessionGroups } = exportsOfAreas

const prefs = {
  groups: [{ id: 'first', name: 'First' }, { id: 'second', name: 'Second' }],
  groupOf: { $1: 'first', $2: 'second', $3: 'deleted' },
}

for (const [id, area, shown, confirmed] of [
  ['$1', undefined, 'first', undefined],
  ['$2', '', 'second', undefined],
  ['$1', 'second', 'second', 'second'],
  ['$2', 'first', 'first', 'first'],
  ['$1', '-', undefined, undefined],
  ['$2', 'deleted', undefined, undefined],
  ['$3', '', undefined, undefined],
]) {
  assert.equal(groupOfSession({ id, area }, prefs), shown, `${id} / ${area}: display`)
  assert.equal(confirmedGroupOf({ id, area }, prefs), confirmed, `${id} / ${area}: confirmed`)
}
const duplicate = { ...prefs, groups: [...prefs.groups, { id: 'first', name: 'Duplicate' }] }
assert.equal(groupOfSession({ id: '$1', area: 'first' }, duplicate), undefined)
assert.equal(groupOfSession({ id: '$1', area: '' }, duplicate), undefined)
console.log('Area membership: explicit group, No group, legacy display, unknown and duplicate ids pass')

async function run() {
  const sent = []
  const sessions = [{ id: '$1', name: 'Alpha' }, { id: '$2', name: 'Beta' }, { id: '$3', name: 'Gamma' }]
  const denied = new ApiError(403, 'Assignment denied.')
  const api = async (path, body) => {
    sent.push({ path, body: { ...body } })
    if (body.session === '$1') throw new ApiError(409, 'Backend stale name')
    if (body.session === '$3') throw denied
  }
  await assert.rejects(assignSessionGroup(api, sessions[0], 'second'), { message: 'This session changed. Refresh and try again.' })
  await assert.rejects(assignSessionGroup(api, sessions[2], ''), error => error === denied)
  sent.length = 0
  const failures = await assignSessionGroups(api, sessions.map(session => ({ session, group: '' })))
  assert.deepEqual(sent, sessions.map(session => ({ path: 'areas/assign', body: { session: session.id, name: session.name, group: '' } })))
  assert.deepEqual(Array.from(failures), ['Alpha: This session changed. Refresh and try again.', 'Gamma: Assignment denied.'])
  console.log('Area assignment: payloads, 409 and generic errors, and named partial failures pass')
}
run().catch(error => { console.error(error); process.exitCode = 1 })
