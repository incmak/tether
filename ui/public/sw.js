// Tether service worker: the offline app shell, notifications and Android Share.
// The manifest share_target posts them to /chat/share; we keep them in a cache until the app attaches them.
const INBOX = 'tether-share-inbox'
const SHELL = 'tether-shell-'
const ENTRY = '/chat/'
const LAST_USED = '/chat/.shell-active'
const ASSET_LIST = '/chat/.shell-assets'
const hashedAsset = path => /^\/chat\/assets\/[^/]+-[\w-]{8}\.[^/]+$/.test(path)
let saving = Promise.resolve()
const manifests = new Map()

async function manifest(response) {
  if (response?.status !== 200 || response.redirected || !response.headers.get('Content-Type')?.startsWith('text/html')) return
  const html = await response.text()
  const json = html.match(/<script type="application\/json" id="tether-shell">([^<]+)<\/script>/)?.[1]
  if (!json) return
  const data = JSON.parse(json)
  if (/^[0-9a-f]{16}$/.test(data.version) && data.boot.length && data.boot.every(hashedAsset)
      && data.assets === `/chat/assets/tether-shell-${data.version.slice(0, 8)}.json`) return data
}

const shellNames = async () => (await caches.keys()).filter(name => name.startsWith(SHELL)).reverse()

async function recentShells() {
  const shells = await Promise.all((await shellNames()).map(async name => {
    const cache = await caches.open(name)
    const [entry, used] = await Promise.all([cache.match(ENTRY), cache.match(LAST_USED)])
    return { name, entry, at: Number(await used?.text()) || 0 }
  }))
  return shells.filter(shell => shell.entry).sort((a, b) => b.at - a.at)
}

async function shellAssets(cache, url) {
  const saved = await cache.match(ASSET_LIST)
  if (saved) return new Set(await saved.json())
  const response = await fetch(url)
  if (!isAsset(response)) throw new Error('The shell asset list is unavailable.')
  const urls = new Set(await response.clone().json())
  await cache.put(ASSET_LIST, response)
  return urls
}

function saveShell(response) {
  // A cache becomes usable only when the entry and all of its startup assets are present.
  saving = saving.catch(() => {}).then(async () => {
    const data = await manifest(response.clone())
    if (!data) return
    const name = SHELL + data.version
    const cache = await caches.open(name)
    if (await cache.match(ENTRY)) {
      await cache.put(ENTRY, response)
      await cache.put(LAST_USED, new Response(String(Date.now())))
      return
    }
    const [urls, ...files] = await Promise.allSettled([shellAssets(cache, data.assets), ...data.boot.map(async url => {
      const file = await asset(url, data)
      if (!isAsset(file)) throw new Error('The shell asset is unavailable.')
    })])
    // Leave successful downloads in place for the next warm. Publish the entry only after all files are saved.
    if (urls.status !== 'fulfilled' || files.some(file => file.status !== 'fulfilled')) return
    await cache.put(LAST_USED, new Response(String(Date.now())))
    await cache.put(ENTRY, response)
    manifests.set(name, urls.value)
    const keep = (await recentShells()).slice(0, 2).map(shell => shell.name)
    for (const old of await shellNames()) {
      if (keep.includes(old)) continue
      await caches.delete(old)
      manifests.delete(old)
    }
  })
  return saving
}

const isAsset = response => response?.status === 200 && !response.redirected
  && !response.headers.get('Content-Type')?.startsWith('text/html')

async function asset(url, warming) {
  const names = await shellNames()
  let target = warming && SHELL + warming.version
  let hit, source
  for (const name of names) {
    const cache = await caches.open(name)
    if (!hit) {
      hit = await cache.match(url)
      if (hit) source = name
    }
    if (!target) {
      if (!manifests.has(name)) {
        const list = await cache.match(ASSET_LIST)
        if (list) manifests.set(name, new Set(await list.json()))
      }
      if (manifests.get(name)?.has(url)) target = name
    }
  }
  if (hit) {
    if (target && source !== target) {
      try { await (await caches.open(target)).put(url, hit.clone()) } catch (error) { if (warming) throw error }
    }
    return hit
  }
  const response = await fetch(url)
  if (target && isAsset(response)) {
    try { await (await caches.open(target)).put(url, response.clone()) } catch (error) { if (warming) throw error }
  }
  return response
}

// The worker can finish saving a new shell after the navigation has used the cached one.
const networkEntry = request => fetch(request, { cache: 'no-cache', signal: new AbortController().signal })

async function navigation(network) {
  const cached = (await recentShells().catch(() => []))[0]?.entry
  const live = network.then(
    response => response.status >= 500 && !response.redirected ? cached ?? response : response,
    () => cached ?? Response.error(),
  )
  if (!cached) return live
  // Race only the arrival of headers. This timer neither cancels the fetch nor limits its body.
  let timer
  const fallback = new Promise(resolve => { timer = setTimeout(resolve, 4000, cached) })
  return Promise.race([live, fallback]).finally(() => clearTimeout(timer))
}

self.addEventListener('install', event => {
  event.waitUntil(networkEntry(ENTRY).then(saveShell).catch(() => {}).then(() => self.skipWaiting()))
})
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()))
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url)
  if (url.origin !== self.location.origin) return
  if (event.request.method === 'GET' && url.pathname.startsWith(ENTRY)) {
    if (event.request.mode === 'navigate') {
      const network = networkEntry(event.request)
      event.waitUntil(network.then(response => saveShell(response.clone())).catch(() => {}))
      event.respondWith(navigation(network))
    } else if (hashedAsset(url.pathname)) {
      event.respondWith(asset(url.pathname).catch(() => fetch(event.request)))
    }
    return
  }
  if (event.request.method !== 'POST' || url.pathname !== '/chat/share') return
  event.respondWith((async () => {
    const form = await event.request.formData()
    const cache = await caches.open(INBOX)
    let index = 0
    for (const file of form.getAll('media')) {
      if (!(file instanceof File)) continue
      const key = `/chat/share-inbox/${Date.now()}-${index++}`
      await cache.put(key, new Response(file, { headers: { 'Content-Type': file.type || 'application/octet-stream', 'X-Name': encodeURIComponent(file.name || 'shared') } }))
    }
    return Response.redirect('/chat/?shared=1', 303)
  })())
})

// One notification per pane, so each update alerts on its own and keeps its own tap, Approve/Deny or Urgent only.
// Android folds 4+ notifications of one app into a group whose tap opens only one pane, so a plain update also offers
// "All agents", which opens the Agents page. An older Tether folded updates into one summary (tag tether-summary);
// a new push closes that leftover.
const SUMMARY = 'tether-summary'
const ICONS = { icon: '/chat/icon-192.png', badge: '/chat/badge-96.png' }
self.addEventListener('push', event => {
  let payload = {}
  try { payload = event.data?.json() || {} } catch { /* still show a notification for an empty push */ }
  event.waitUntil(notify(payload))
})
async function notify(payload) {
  const title = payload.title || 'Tether', body = payload.body || ''
  for (const item of await self.registration.getNotifications({ tag: SUMMARY })) item.close()
  await self.registration.showNotification(title, { ...ICONS, body, tag: payload.tag, silent: payload.silent === true,
    data: { session: payload.session, thread: payload.thread, approval: payload.approval, holdEpoch: payload.holdEpoch, body: payload.body,
      review: payload.review, go: payload.go, reminder: payload.reminder, occ: payload.occ },
    // A plain yes/no prompt gets Approve and Deny (the server picked it as safe to answer from here); others get Urgent only.
    // Antigravity gets Approve and Open (deny: false): its quick Deny is not bound to the verified chooser (B967).
    actions: payload.approval ? [{ action: 'approve', title: 'Approve' },
      payload.deny === false ? { action: 'open', title: 'Open' } : { action: 'deny', title: 'Deny' }]
      : payload.review ? [{ action: 'resend', title: 'Ask again' }, { action: 'latest', title: 'Send this reply' }]
      : payload.reminder ? [{ action: 'reminder-done', title: 'Done' }, { action: 'reminder-snooze', title: 'Snooze 1 h' }]
      : payload.session ? [{ action: 'mute', title: 'Urgent only' }, { action: 'agents', title: 'All agents' }] : [],
  })
}
// Answer the prompt by its id. The server checks the prompt on screen is still that one, so an old notification cannot
// approve a newer request. The result replaces the notification quietly; a refusal says why and opens the pane on tap.
async function answer(notification, approve) {
  const { session, thread, approval, holdEpoch, body } = notification.data || {}
  let error = '', open = false
  try {
    const response = await fetch('/mobile/api/approval', { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Codex-Mobile': '1' },
      body: JSON.stringify({ session, thread, approval, holdEpoch, action: approve ? 'approve' : 'reject' }) })
    if (!response.ok) {
      const refusal = await response.json().catch(() => ({}))
      error = refusal.error || `Error ${response.status}`
      open = refusal.open === true
    }
  } catch { error = 'Could not reach the server.' }
  const title = error ? `${notification.title}: not ${approve ? 'approved' : 'denied'}` : `${notification.title}: ${approve ? 'Approved' : 'Denied'}`
  await self.registration.showNotification(title, { body: error ? `${error} Tap to open.` : (body || ''), tag: notification.tag, silent: !error,
    icon: '/chat/icon-192.png', badge: '/chat/badge-96.png', data: { session } })
  // The server refused this action on purpose and asks for the tab (an older Antigravity notification's Deny, B967): open
  // it now, while the tap still allows a new window.
  if (open) await openPane(session)
  if (!error) {
    await new Promise(resolve => setTimeout(resolve, 4000))
    for (const shown of await self.registration.getNotifications({ tag: notification.tag })) if (shown.title === title) shown.close()
  }
}
// A stalled review: ask the reviewer again, or send its latest reply. The server checks the review id, so an old
// notification does nothing. A refusal says why and opens the worker tab on tap.
async function resumeReview(notification, action) {
  const { session, review } = notification.data || {}
  let error = ''
  try {
    const response = await fetch('/mobile/api/review-stalled', { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Codex-Mobile': '1' },
      body: JSON.stringify({ worker: review.worker, reviewer: review.reviewer, id: review.id, action }) })
    if (!response.ok) error = (await response.json().catch(() => ({}))).error || `Error ${response.status}`
  } catch { error = 'Could not reach the server.' }
  const done = action === 'resend' ? 'Asked the reviewer again' : 'Sent the reply'
  const title = error ? 'Review stalled: not done' : done
  await self.registration.showNotification(title, { body: error ? `${error} Tap to open.` : '', tag: notification.tag, silent: !error,
    icon: '/chat/icon-192.png', badge: '/chat/badge-96.png', data: { session } })
  if (!error) {
    await new Promise(resolve => setTimeout(resolve, 4000))
    for (const shown of await self.registration.getNotifications({ tag: notification.tag })) if (shown.title === title) shown.close()
  }
}
// A reminder: Done, or Snooze for an hour, without opening a window. A refusal (say it was deleted) says why, and a tap
// on that opens Reminders.
async function reminderAction(notification, action) {
  const { reminder, occ } = notification.data || {}
  const done = action === 'reminder-done'
  let error = ''
  let changed = false
  try {
    const response = await fetch(`/mobile/api/reminders/${done ? 'done' : 'snooze'}`, { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Codex-Mobile': '1' },
      body: JSON.stringify(done ? { id: reminder, occ } : { id: reminder, occ, for: 3600 }) })
    if (!response.ok) {
      changed = response.status === 409
      error = (await response.json().catch(() => ({}))).error || `Error ${response.status}`
    }
  } catch { error = 'Could not reach the server.' }
  if (!error) return
  const title = changed ? 'Reminder changed' : `Reminder: not ${done ? 'done' : 'snoozed'}`
  await self.registration.showNotification(title, { ...ICONS, body: changed ? error : `${error} Tap to open.`,
    tag: `${notification.tag}-action`, data: { go: 'reminders', reminder } })
}
self.addEventListener('notificationclick', event => {
  event.notification.close()
  const session = event.notification.data?.session
  if ((event.action === 'resend' || event.action === 'latest') && event.notification.data?.review) {
    event.waitUntil(resumeReview(event.notification, event.action))
    return
  }
  if ((event.action === 'approve' || event.action === 'deny') && event.notification.data?.approval) {
    event.waitUntil(answer(event.notification, event.action === 'approve'))
    return
  }
  if ((event.action === 'reminder-done' || event.action === 'reminder-snooze') && event.notification.data?.reminder) {
    event.waitUntil(reminderAction(event.notification, event.action))
    return
  }
  if (event.action === 'mute' && session) {
    // One tap from the notification: no window opens.
    event.waitUntil(fetch('/mobile/api/push/level', { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Codex-Mobile': '1' }, body: JSON.stringify({ session, level: 'urgent' }) }))
    return
  }
  const go = event.action === 'agents' ? 'agents' : event.notification.data?.go
  // A reminder opens on that reminder, not only the list.
  const reminder = go === 'reminders' && typeof event.notification.data?.reminder === 'string' ? event.notification.data.reminder : undefined
  event.waitUntil(['agents', 'work', 'factory', 'captain', 'cleanup', 'reminders', 'spend-limits'].includes(go) ? openPage(go, reminder) : openPane(session))
})
// "All agents" (or an old summary) opens the Agents page; a work item question opens Needs you; a paused paid route
// opens Settings › Spend limits. In the open Tether window when there is one, else in a new window.
async function openPage(go, reminder) {
  const chat = await lastWindow()
  if (chat) {
    chat.postMessage(reminder ? { go, reminder } : { go })
    try { await chat.focus(); return } catch { /* fall through and open a window */ }
  }
  await self.clients.openWindow(`/chat/?go=${go}${reminder ? `&reminder=${encodeURIComponent(reminder)}` : ''}`)
}
async function lastWindow() {
  const windows = (await self.clients.matchAll({ type: 'window', includeUncontrolled: true })).filter(client => {
    const at = new URL(client.url)
    return at.origin === self.location.origin && at.pathname.startsWith('/chat/')
  })
  return windows.find(client => client.focused) ?? windows.find(client => client.visibilityState === 'visible') ?? windows[0]
}
// Open the pane from the notification. Prefer the Tether window the person last used: focused, then visible, then any.
// Send the pane first: focus() can be refused (another macOS Space, or Chrome in the background), and a refusal must not
// leave the window on the old pane. If no window takes focus, open a new one on the pane.
async function openPane(session) {
  const url = '/chat/' + (session ? `?session=${encodeURIComponent(session)}` : '')
  const chat = await lastWindow()
  if (chat) {
    if (session) chat.postMessage({ session })
    try { await chat.focus(); return } catch { /* fall through and open a window */ }
  }
  await self.clients.openWindow(url)
}
