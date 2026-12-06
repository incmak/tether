const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

for (const holdEpoch of ['boot:7', undefined]) {
  test(holdEpoch ? 'notification approval posts the captured epoch' : 'old notification refusal opens the tab', async () => {
    const events = new Map(), shown = [], writes = []
    const self = {
      addEventListener: (name, listener) => events.set(name, listener),
      registration: {
        getNotifications: async () => [],
        showNotification: async (title, options) => shown.push({ title, ...options }),
      },
    }
    vm.runInNewContext(readFileSync(path.join(__dirname, 'public/sw.js'), 'utf8'), {
      self, fetch: async (url, options) => {
        assert.equal(url, '/mobile/api/approval')
        writes.push(JSON.parse(options.body))
        return { ok: false, status: 409, json: async () => ({ error: 'Reload the page, then try again.' }) }
      },
    })
    let work
    const waitUntil = promise => { work = promise }
    const scope = { session: '%4', thread: 'thread', approval: 'visible' }
    events.get('push')({ data: { json: () => ({ title: 'Claude', ...scope, holdEpoch }) }, waitUntil })
    await work
    events.get('notificationclick')({
      action: 'approve', notification: { ...shown[0], close() {} }, waitUntil,
    })
    await work
    assert.deepEqual(writes, [{ ...scope, ...(holdEpoch && { holdEpoch }), action: 'approve' }])
    assert.equal(shown[1].title, 'Claude: not approved')
    assert.match(shown[1].body, /Reload the page, then try again\. Tap to open\./)
    assert.equal(shown[1].data.session, scope.session)
  })
}

test('an Antigravity notification shows Approve and Open, and Open opens the tab without a write', async () => {
  const events = new Map(), shown = [], writes = [], opened = []
  const self = {
    addEventListener: (name, listener) => events.set(name, listener),
    registration: {
      getNotifications: async () => [],
      showNotification: async (title, options) => shown.push({ title, ...options }),
    },
    clients: {
      matchAll: async () => [],
      openWindow: async url => { opened.push(url); return null },
    },
  }
  vm.runInNewContext(readFileSync(path.join(__dirname, 'public/sw.js'), 'utf8'), {
    self, fetch: async (url, options) => { writes.push([url, options]); return { ok: true, json: async () => ({}) } },
  })
  let work
  const waitUntil = promise => { work = promise }
  events.get('push')({ data: { json: () => ({ title: 'Antigravity', session: '%4', thread: 't', approval: 'visible', deny: false }) }, waitUntil })
  await work
  assert.deepEqual(Array.from(shown[0].actions, action => action.action), ['approve', 'open'])
  events.get('push')({ data: { json: () => ({ title: 'Claude', session: '%5', thread: 't', approval: 'visible' }) }, waitUntil })
  await work
  assert.deepEqual(Array.from(shown[1].actions, action => action.action), ['approve', 'deny'])
  events.get('notificationclick')({ action: 'open', notification: { ...shown[0], close() {} }, waitUntil })
  await work
  assert.deepEqual(writes, [])
  assert.equal(opened.length, 1)
})

test('an old Antigravity Deny tap shows the refusal and opens the tab when the server asks', async () => {
  const events = new Map(), shown = [], writes = [], opened = []
  const self = {
    addEventListener: (name, listener) => events.set(name, listener),
    registration: {
      getNotifications: async () => [],
      showNotification: async (title, options) => shown.push({ title, ...options }),
    },
    clients: {
      matchAll: async () => [],
      openWindow: async url => { opened.push(url); return null },
    },
  }
  const error = 'Deny from a notification is off for Antigravity. Open the tab to answer.'
  vm.runInNewContext(readFileSync(path.join(__dirname, 'public/sw.js'), 'utf8'), {
    self, fetch: async (url, options) => {
      writes.push(JSON.parse(options.body))
      return { ok: false, status: 409, json: async () => ({ error, open: true }) }
    },
  })
  let work
  const waitUntil = promise => { work = promise }
  // A notification from before B967's cut: no deny flag, so it still shows Deny.
  events.get('push')({ data: { json: () => ({ title: 'Antigravity', session: '%4', thread: 't', approval: 'visible' }) }, waitUntil })
  await work
  assert.deepEqual(Array.from(shown[0].actions, action => action.action), ['approve', 'deny'])
  events.get('notificationclick')({ action: 'deny', notification: { ...shown[0], close() {} }, waitUntil })
  await work
  assert.deepEqual(writes, [{ session: '%4', thread: 't', approval: 'visible', action: 'reject' }])
  assert.equal(shown[1].title, 'Antigravity: not denied')
  assert.equal(shown[1].body, `${error} Tap to open.`)
  assert.deepEqual(opened, ['/chat/?session=%254'])
})
