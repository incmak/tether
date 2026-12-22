// The Command Center & Factory Floor view (src/Factory.tsx) against a build, with fixture data only.
// Checks full-bleed night-shift dark Floor, URL deep links (#task-B71), Queue/Goals/Task switching,
// per-project selector & cross-project alerts, server-persisted Goal Bays (rename + undo + 409 conflict refresh + task move override),
// on-demand Filter drawer, Sound & Alerts Studio, framed translucent-scrim modals (Answer + Antigravity showWhole, History, Handled + Approval Rules),
// bottom Friday + Command bar (Dictate button a11y, realistic focused_pane routing, B356 confirm_token, ambiguous queue_action, B577 sleeping refusal),
// WCAG 2.1.4 focus-scoped row shortcuts, Escape focus restoration & deadlock prevention, buffered live updates bar,
// server phase history reporting & retry, worktree sweep, stale/error/empty states, urgent-ask suppression,
// and zero sideways scroll / >=24 px targets from 320 px to 1920 px.
// Run: cd ui && pnpm run build && node test_factory_ui.cjs (or SHOTS=dir DIST=<build> node test_factory_ui.cjs).
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = process.env.SHOTS || ''
const ORIGIN = 'http://localhost:7811'
const NOW = Date.now()
const iso = minutes => new Date(NOW - minutes * 60000).toISOString()
const tool = (name, title, minutes) => ({ name, title, at: iso(minutes) })
const pane = (id, name, extra = {}) => ({
  id,
  tmux_session: '$1',
  label: `tether:${id}`,
  pane_name: name,
  agent: 'claude',
  dir: '/srv/tether',
  state: 'Idle',
  writable: true,
  thread: id,
  approval: null,
  ...extra,
})

const panes = [
  pane('%1', 'Automation', { state: 'Working' }),
  pane('%2', 'Factory View', { state: 'Working', reviewers: ['%3'] }),
  pane('%3', 'Factory review', { agent: 'codex', state: 'Idle' }),
  pane('%4', 'B71 Part 2', { state: 'Working' }),
  pane('%5', 'Dev servers', {
    state: 'Approval',
    since: Math.floor(NOW / 1000) - 240,
    needs: { kind: 'approval', text: 'Allow Bash: kill 4123?' },
    approval: {
      id: 'ap-5',
      actionable: true,
      text: 'Allow Bash: kill 4123?',
      options: [{ id: 1, text: 'Yes, allow once' }, { id: 2, text: 'No, deny' }],
    },
  }),
  pane('%6', 'BriskBot people', {
    tmux_session: '$2',
    dir: '/srv/briskbot',
    state: 'Approval',
    since: Math.floor(NOW / 1000) - 420,
    needs: { kind: 'approval', text: 'Allow Bash: pytest bot/test_people.py?' },
    approval: {
      id: 'ap-6',
      actionable: true,
      text: 'Allow Bash: pytest bot/test_people.py?',
      options: [{ id: 1, text: 'Yes, allow once' }, { id: 2, text: 'No, deny' }],
    },
  }),
  pane('%7', 'Docs pass', { agent: 'codex', state: 'Working' }),
  pane('%8', 'Release notes', { finished: NOW / 1000 - 3 * 3600 }),
  pane('%9', 'Login fix', { agent: 'antigravity', state: 'Working' }),
  pane('%11', 'Factory helper', { agent: 'codex', parent: '%2' }),
  pane('%12', 'Factory advisor', { role: 'advisor', parent: '%11' }),
]

const backlog = [
  '## tether',
  '- [ ] Factory view (claude · pane %1) #B191',
  '  - Doing: claude · pane %1',
  '  - Worker tab: Factory View.',
  '- [ ] Unified task list, part 2 #B71',
  '  - Doing: claude · pane %4',
  '- [ ] Dev servers manager #B190',
  '  - Doing: claude · pane %5',
  '- [ ] Touch pinch zoom on the board #B192',
  '- [ ] Export the backlog as CSV #B193',
  '- [ ] Quiet hours for notifications #B194',
  '- [x] Launch: pass project folders as additionalDirectories #B188',
  `  - Done: ${new Date(NOW - 2 * 3600000).toISOString().slice(0, 16).replace('T', ' ')} · 5d59421 deployed`,
  '## briskbot',
  '- [ ] BriskBot per person #B168',
  '  - Doing: claude · pane %6',
].join('\n')

const factoryData = (moved = false) => ({
  now: NOW / 1000,
  days: 2,
  tools: {
    '%1': [tool('Bash', 'agent_tab_cli.py wait --pane %2', 2)],
    '%2': [tool('Read', 'src/Factory.tsx', 9), tool('Edit', 'src/Factory.tsx', 6), tool('Bash', 'cd ui && npx tsc -b', 1)],
    '%3': [tool('Read', 'src/factoryModel.ts', 50)],
    '%4': moved
      ? [tool('Edit', 'src/Tasks.tsx', 3), tool('Bash', 'python3 scripts/deploy-ui.py /tmp/b ui/dist', 0)]
      : [tool('Read', 'src/Tasks.tsx', 8), tool('Edit', 'src/Tasks.tsx', 3)],
    '%5': [tool('Bash', 'kill 4123', 1)],
    '%6': [tool('Edit', 'bot/people.py', 95)],
    '%7': [tool('Read', 'README.md', 4), tool('Grep', 'deploy', 3)],
    '%8': [tool('Edit', 'RELEASES.md', 190)],
  },
  deployed: [{ at: Math.round(NOW / 1000 - 2 * 3600), timed: true, commit: '5d59421', text: '5d59421 B188 new Claude tabs no longer stop', refs: ['B188'] }],
  sweep: {
    at: Math.round(NOW / 1000 - 12 * 60),
    every: 1800,
    lines: [
      { pane: '%4', name: 'B71 Part 2', branch: 'b71-part2', kind: 'behind', text: '6 commits behind main. Rebase by hand.' },
      { pane: '%4', name: 'B71 Part 2', branch: 'b71-part2', kind: 'checks', text: '2 checks fail on 4c1e9a0: test, lint.' },
      { pane: '%8', name: 'Release notes', branch: 'release-notes-long-branch-name', kind: 'idle', text: 'Idle for 3 h.' },
    ],
  },
  commits: [
    { hash: '5d59421', at: Math.round(NOW / 1000 - 2.2 * 3600), subject: 'Launch: pass project folders as additionalDirectories (B188)', refs: ['B188'], repo: 'tether' },
    { hash: '4c1e9a0', at: Math.round(NOW / 1000 - 40 * 60), subject: 'Tasks: one list for agent tasks and backlog (B71)', refs: ['B71'], repo: 'tether' },
  ],
})

const screenText = 'Tasks.tsx  ▸ Edit  src/Tasks.tsx\n\n  ✓ 14 tests pass\n\n⏺ Next: run the deploy check.\n'
const base = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  reminders: emptyApiFixtures.reminders,
  undo: emptyApiFixtures.undo,
  chat: { messages: [], busy: false, thread: '%1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [], context: { percent: 31 } },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'side-shells': { shells: [] }, update: { current: '0.0.0', latest: '0.0.0', available: false },
  host: { name: 'Studio', office: false }, catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  usage: { claude: null, codex: null },
  'work/board': {
    projects: [{ name: 'tether', prefix: 'T', folder: '/srv/tether', feeds: [], triage: '', work: '', jira: '', qaStatus: '', jiraUser: '' }],
    items: [],
  },
  'attention/log': { entries: [], handled_today: 0, today_start: Math.floor(NOW / 1000) - 3600, zone: 'Asia/Kolkata' },
  'command-history': { entries: [], next: null, facets: { total: 0, projects: [], oldest: null, newest: null } },
  'command/auto': {
    entries: [
      {
        id: 'auto-1',
        at: Math.floor(NOW / 1000) - 900,
        task: 'B191',
        summary: 'Auto-approved Bash pnpm exec tsc --noEmit on Factory View (%2).',
        rule: 'approval_rule',
        status: 'applied',
        undo: null,
      },
      {
        id: 'auto-2',
        at: Math.floor(NOW / 1000) - 300,
        task: 'B188',
        summary: 'Verified commit 5d59421 deployed with proof.',
        rule: 'finished_with_proof',
        status: 'seen',
        undo: null,
      },
    ],
    today_count: 2,
    today_start: Math.floor(NOW / 1000) - 3600,
    zone: 'Asia/Kolkata',
  },
}
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }

const isSleepingPane = p => Boolean(p && (p.sleeping || p.state === 'Asleep'))
const isWaitingPane = p => Boolean(
  p && !isSleepingPane(p)
  && (p.state === 'Approval' || p.state === 'Question' || Boolean(p.approval) || Boolean(p.ask && !p.ask.later)),
)
const targetOf = p => ({
  pane: p.id,
  name: p.pane_name || p.label || p.id,
  thread: p.thread ?? null,
  ask_id: p.ask?.id ?? null,
})
const confirmBindingOf = (kind, p, text) => ({
  kind,
  pane: p.id,
  ...(p.thread ? { thread: p.thread } : {}),
  ...(p.holdEpoch != null ? { hold_epoch: p.holdEpoch } : {}),
  ...(p.ask?.id ? { ask_id: p.ask.id } : {}),
  ...(p.approval?.id ? { approval_id: p.approval.id } : {}),
  ...(text ? { text } : {}),
})
const RESERVED_RULE_RE = /\b(?:rm\s+-[^\s]*[rf]|git\s+push\s+.*--force|git\s+reset\s+--hard|drop\s+table|npm\s+publish)\b/i

async function main() {
  let browser, page, failed = 0
  const pageErrors = []
  const check = (name, ok, why = '') => {
    if (ok) console.log(`ok ${name}`)
    else { failed++; console.log(`FAIL ${name} ${why}`) }
  }

  const history = Object.fromEntries(Object.entries({
    B191: 'verify', B190: 'build', B192: 'inbox', B193: 'inbox', B194: 'inbox', B188: 'done', B168: 'build',
    '%7': 'spec', '%8': 'done', '%9': 'build',
  }).map(([id, phase]) => [id, [{ phase, at: NOW - 60000 }]]))
  history.B71 = [{ phase: 'inbox', at: NOW - 26 * 3600000 }, { phase: 'build', at: NOW - 2 * 3600000 }]

  const initialGoals = () => ({
    version: 1,
    renames: {},
    moves: {},
    custom_bays: { 'custom::release-cut': { name: 'Release cut', project: 'tether' } },
    ai_labels: {},
    updated_at: NOW,
  })

  const state = {
    panes,
    backlog,
    moved: false,
    factory: 'ok',
    factoryPoll: 0,
    rejectHistory: false,
    reports: [],
    approvals: [],
    sentMessages: [],
    queueActions: [],
    startedTabs: [],
    sleepCalls: [],
    goals: initialGoals(),
    goalCalls: [],
    approvalRules: { enabled: false, rules: [] },
    routedCommands: [],
    executedCommands: [],
    commandRecords: [],
    confirmTokens: new Map(),
    receipts: new Map(),
    history,
  }
  const reportsDeploy = body => body.moves.some(move => move.task === 'B71' && move.phase === 'deploy')
  const deployReports = () => state.reports.filter(({ body }) => reportsDeploy(body))
  let sessionGate, historyRetryGate, factoryGate
  let tokenSeq = 0

  const cloneGoals = () => ({
    version: state.goals.version,
    renames: { ...state.goals.renames },
    moves: { ...state.goals.moves },
    custom_bays: Object.fromEntries(Object.entries(state.goals.custom_bays).map(([k, v]) => [k, { ...v }])),
    ai_labels: Object.fromEntries(Object.entries(state.goals.ai_labels).map(([k, v]) => [k, { ...v }])),
    updated_at: state.goals.updated_at,
  })

  const setupPage = async p => {
    p.setDefaultTimeout(10000)
    p.on('pageerror', error => pageErrors.push(error.stack))
    await p.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
    await p.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore({ prefs: { selected: '%1' } })
    await p.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== ORIGIN) return route.abort('blockedbyclient')
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.includes('/api/')) {
        const endpoint = url.pathname.split('/api/')[1]
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
        if (endpoint === 'factory/history' && request.method() === 'POST') {
          const body = request.postDataJSON()
          state.reports.push({ body, poll: state.factoryPoll, header: request.headers()['x-codex-mobile'] })
          if (reportsDeploy(body)) {
            if (state.rejectHistory) {
              state.rejectHistory = false
              return route.fulfill({ status: 503, json: { error: 'Phase history is unavailable' } })
            }
            await historyRetryGate
          }
          for (const { task, phase } of body.moves) {
            const entries = state.history[task] ??= []
            if (entries.at(-1)?.phase !== phase) entries.push({ phase, at: NOW })
          }
          return route.fulfill({ json: { ok: true } })
        }
        if (endpoint === 'factory/goals') {
          if (request.method() === 'GET') {
            return route.fulfill({ json: state.factory === 'empty' ? { version: 0, renames: {}, moves: {}, custom_bays: {}, ai_labels: {}, updated_at: NOW } : cloneGoals() })
          }
          const body = request.postDataJSON()
          state.goalCalls.push(body)
          if (typeof body.version === 'number' && body.version !== state.goals.version) {
            return route.fulfill({ status: 409, json: { error: 'Goal bays changed elsewhere.', state: cloneGoals() } })
          }
          let undo = null
          if (body.action === 'rename') {
            const prev = state.goals.renames[body.bay_id]
            state.goals.renames[body.bay_id] = body.name
            state.goals.version += 1
            undo = prev === undefined ? { action: 'reset_rename', bay_id: body.bay_id } : { action: 'rename', bay_id: body.bay_id, name: prev }
          } else if (body.action === 'reset_rename') {
            const prev = state.goals.renames[body.bay_id]
            delete state.goals.renames[body.bay_id]
            state.goals.version += 1
            if (prev !== undefined) undo = { action: 'rename', bay_id: body.bay_id, name: prev }
          } else if (body.action === 'move') {
            const prev = state.goals.moves[body.task_id]
            state.goals.moves[body.task_id] = body.bay_id
            state.goals.version += 1
            undo = prev === undefined ? { action: 'remove_move', task_id: body.task_id } : { action: 'move', task_id: body.task_id, bay_id: prev }
          } else if (body.action === 'remove_move') {
            const prev = state.goals.moves[body.task_id]
            delete state.goals.moves[body.task_id]
            state.goals.version += 1
            if (prev !== undefined) undo = { action: 'move', task_id: body.task_id, bay_id: prev }
          } else if (body.action === 'suggest_labels') {
            const applied = {}
            const addedIds = []
            for (const bay of (Array.isArray(body.bays) ? body.bays : [])) {
              if (!bay || typeof bay.id !== 'string') continue
              const tasks = Array.isArray(bay.tasks) ? bay.tasks : []
              const blocked = tasks.filter(t => t.blocked).length
              const working = tasks.filter(t => t.working).length
              const aiName = bay.id.includes('briskbot')
                ? 'BriskBot People'
                : bay.id.includes('tether')
                  ? 'Tether Core Floor'
                  : (bay.name || bay.id)
              const parts = []
              if (blocked) parts.push(`${blocked} blocked on permission`)
              if (working) parts.push(`${working} building`)
              const summary = parts.length ? parts.join(' · ') : 'No active tasks · quiet'
              if (!(bay.id in state.goals.ai_labels)) addedIds.push(bay.id)
              const entry = { name: aiName, summary, source: 'llm', updated_at: NOW }
              state.goals.ai_labels[bay.id] = entry
              applied[bay.id] = entry
            }
            state.goals.version += 1
            undo = addedIds.length ? { action: 'clear_ai_labels', bay_ids: addedIds } : null
            const snap = cloneGoals()
            return route.fulfill({ json: { ok: true, ...snap, state: snap, source: 'llm', applied, undo } })
          } else if (body.action === 'clear_ai_labels') {
            const removed = { ...state.goals.ai_labels }
            if (Array.isArray(body.bay_ids)) {
              for (const id of body.bay_ids) delete state.goals.ai_labels[id]
            } else {
              state.goals.ai_labels = {}
            }
            state.goals.version += 1
            if (Object.keys(removed).length) undo = { action: 'apply_ai_labels', labels: removed }
          }
          const snap = cloneGoals()
          return route.fulfill({ json: { ...snap, state: snap, undo } })
        }
        if (endpoint === 'approval-rules') {
          if (request.method() === 'GET') return route.fulfill({ json: { enabled: state.approvalRules.enabled, rules: [...state.approvalRules.rules] } })
          const body = request.postDataJSON()
          if (body.action === 'toggle_global') state.approvalRules.enabled = Boolean(body.enabled)
          else if (body.action === 'add') {
            const pat = String(body.pattern || '').trim()
            if (!pat) return route.fulfill({ status: 400, json: { error: 'Enter an exact command or target pattern.' } })
            if (RESERVED_RULE_RE.test(pat)) {
              return route.fulfill({ status: 400, json: { error: 'Reserved action blocked (AGENTS.md): force-push or destructive git.' } })
            }
            state.approvalRules.rules.push({
              id: `rule-${state.approvalRules.rules.length + 1}`,
              project: body.project || '*',
              tool: body.tool || 'Bash',
              pattern: pat,
              choice: body.choice || 'Yes',
              enabled: true,
              created_at: Math.floor(NOW / 1000),
              hits: 0,
            })
          } else if (body.action === 'toggle') {
            const found = state.approvalRules.rules.find(r => r.id === body.id)
            if (found) found.enabled = Boolean(body.enabled)
          } else if (body.action === 'delete') {
            state.approvalRules.rules = state.approvalRules.rules.filter(r => r.id !== body.id)
          }
          return route.fulfill({ json: { enabled: state.approvalRules.enabled, rules: [...state.approvalRules.rules] } })
        }
        if (endpoint === 'command/route' && request.method() === 'POST') {
          const body = request.postDataJSON()
          state.routedCommands.push(body)
          const raw = (body.text || '').trim()
          const low = raw.toLowerCase()
          const normalized = low.replace(/[.!]+$/, '').trim()
          const focused = typeof body.focused_pane === 'string' && body.focused_pane.trim() ? body.focused_pane.trim() : null
          if (raw.startsWith('>')) return route.fulfill({ json: { kind: 'navigate', arg: raw.slice(1).trim(), write: false } })
          if (raw.startsWith('?')) {
            return route.fulfill({
              json: {
                kind: 'status',
                write: false,
                answer: '2 tasks wait on you: B190 (blocked), B168 (blocked).',
                refs: ['%5', '%6'],
              },
            })
          }
          if (raw.startsWith('@')) {
            const atMatch = /^@(\S+)(?:\s+([\s\S]*))?$/.exec(raw)
            const ref = atMatch ? atMatch[1].replace(/[:,]+$/, '').trim() : ''
            const msgBody = atMatch ? (atMatch[2] || '').trim() : ''
            const found = state.panes.find(item => item.id === ref || (item.pane_name || '').toLowerCase() === ref.toLowerCase())
            if (!found) {
              return route.fulfill({ json: { kind: 'bad_target', ref, write: false, error: `No tab matches @${ref}.` } })
            }
            if (isSleepingPane(found)) {
              return route.fulfill({ json: { kind: 'bad_target', ref, write: false, asleep: true, error: 'Tab is asleep. Wake it first before sending.' } })
            }
            return route.fulfill({
              json: {
                kind: 'send',
                write: true,
                needs_confirm: false,
                target: targetOf(found),
                body: msgBody,
              },
            })
          }
          if (['handled', 'mark handled', 'later', 'mark later'].includes(normalized)) {
            const action = normalized.includes('later') ? 'later' : 'handled'
            if (focused) {
              const fp = state.panes.find(item => item.id === focused)
              if (!fp) return route.fulfill({ json: { kind: 'bad_target', ref: focused, write: false, error: `Focused tab ${focused} was not found.` } })
              if (isSleepingPane(fp)) {
                return route.fulfill({ json: { kind: 'bad_target', ref: focused, write: false, asleep: true, error: 'Tab is asleep. Wake it first before sending.' } })
              }
              return route.fulfill({
                json: {
                  kind: 'queue_action',
                  action,
                  write: true,
                  needs_confirm: false,
                  target: targetOf(fp),
                },
              })
            }
            const waiting = state.panes.filter(isWaitingPane)
            if (!waiting.length) {
              return route.fulfill({ json: { kind: 'bad_target', ref: '', write: false, error: `No focused or waiting tab to mark ${action}.` } })
            }
            if (waiting.length > 1) {
              return route.fulfill({
                json: {
                  kind: 'ambiguous',
                  ref: null,
                  write: false,
                  action,
                  candidates: waiting.slice(0, 3).map(targetOf),
                  error: `Multiple tabs are waiting. Pick which tab to mark ${action}.`,
                },
              })
            }
            const sole = waiting[0]
            const tok = `v1.testnonce${String(++tokenSeq).padStart(12, '0')}.9999999999999.sig`
            state.confirmTokens.set(tok, { pane: sole.id, name: sole.pane_name, thread: sole.thread, body: action })
            return route.fulfill({
              json: {
                kind: 'queue_action',
                action,
                write: true,
                needs_confirm: true,
                guessed: true,
                target: targetOf(sole),
                confirm_token: tok,
                confirm_binding: confirmBindingOf(`queue_action:${action}`, sole),
                readback: `Mark ${sole.pane_name} (${sole.id}) ${action}?`,
              },
            })
          }
          if (['approve', 'yes', 'allow', 'deny', 'no', 'ok', 'go', 'ship', 'skip'].includes(normalized)) {
            if (focused) {
              const fp = state.panes.find(item => item.id === focused)
              if (!fp) return route.fulfill({ json: { kind: 'bad_target', ref: focused, write: false, error: `Focused tab ${focused} was not found.` } })
              if (isSleepingPane(fp)) {
                return route.fulfill({ json: { kind: 'bad_target', ref: focused, write: false, asleep: true, error: 'Tab is asleep. Wake it first before sending.' } })
              }
              if (isWaitingPane(fp)) {
                return route.fulfill({
                  json: {
                    kind: 'send',
                    write: true,
                    needs_confirm: false,
                    target: targetOf(fp),
                    body: raw,
                  },
                })
              }
              const tok = `v1.testnonce${String(++tokenSeq).padStart(12, '0')}.9999999999999.sig`
              state.confirmTokens.set(tok, { pane: fp.id, name: fp.pane_name, thread: fp.thread, body: raw })
              return route.fulfill({
                json: {
                  kind: 'send',
                  write: true,
                  needs_confirm: true,
                  target: targetOf(fp),
                  body: raw,
                  confirm_token: tok,
                  confirm_binding: confirmBindingOf('send', fp, raw),
                  readback: `Send "${raw}" to ${fp.pane_name} (${fp.id})?`,
                },
              })
            }
            const target = state.panes.find(item => item.id === '%5' && isWaitingPane(item)) || state.panes.find(isWaitingPane)
            if (!target) {
              return route.fulfill({ json: { kind: 'bad_target', ref: '', write: false, error: 'No waiting tab to reply to.' } })
            }
            const tok = `v1.testnonce${String(++tokenSeq).padStart(12, '0')}.9999999999999.sig`
            state.confirmTokens.set(tok, { pane: target.id, name: target.pane_name, thread: target.thread, body: raw })
            return route.fulfill({
              json: {
                kind: 'send',
                write: true,
                needs_confirm: true,
                guessed: true,
                target: targetOf(target),
                body: raw,
                confirm_token: tok,
                confirm_binding: confirmBindingOf('send', target, raw),
                readback: `Send "${raw}" to ${target.pane_name} (${target.id})?`,
              },
            })
          }
          const startMatch = /^(?:start\s+|new\s+task\s*:\s*)(.+)$/i.exec(raw)
          if (startMatch && startMatch[1].trim()) {
            const taskBody = startMatch[1].trim()
            const proj = typeof body.project === 'string' ? body.project.trim() : ''
            const tok = `v1.testnonce${String(++tokenSeq).padStart(12, '0')}.9999999999999.sig`
            state.confirmTokens.set(tok, { kind: 'start_preview', project: proj, body: taskBody })
            return route.fulfill({
              json: {
                kind: 'start_preview',
                write: true,
                needs_confirm: true,
                project: proj,
                body: taskBody,
                confirm_token: tok,
                confirm_binding: { kind: 'start_preview', text: taskBody, ...(proj ? { task_id: proj } : {}) },
                readback: proj ? `Start new tab in ${proj}: ${taskBody}?` : `Start new tab: ${taskBody}?`,
              },
            })
          }
          return route.fulfill({
            json: {
              kind: 'status',
              write: false,
              answer: '2 tasks wait on you: B190 (blocked), B168 (blocked).',
              refs: ['%5', '%6'],
            },
          })
        }
        if (endpoint === 'command/execute' && request.method() === 'POST') {
          const body = request.postDataJSON()
          state.executedCommands.push(body)
          const raw = (body.text || '').trim()
          const normalized = raw.toLowerCase().replace(/[.!]+$/, '').trim()
          const startMatch = /^(?:start\s+|new\s+task\s*:\s*)(.+)$/i.exec(raw)
          if (startMatch && startMatch[1].trim()) {
            const taskBody = startMatch[1].trim()
            if (!body.confirm_token) {
              return route.fulfill({ status: 409, json: { ok: false, needs_confirm: true, kind: 'start_preview', error: 'Confirmation token is required.' } })
            }
            const info = state.confirmTokens.get(body.confirm_token)
            if (!info || info.kind !== 'start_preview') {
              return route.fulfill({ status: 409, json: { ok: false, error: 'Confirmation token invalid or replayed.' } })
            }
            state.confirmTokens.delete(body.confirm_token)
            const started = { pane: '%14', name: `${taskBody} Touch pinch zoom`, agent: 'claude' }
            state.startedTabs.push({ text: raw, body: taskBody, project: body.project || '', op_id: body.op_id, confirm_token: body.confirm_token, started })
            const result = {
              ok: true,
              kind: 'start_preview',
              write: true,
              status: 'sent',
              project: body.project || '',
              body: taskBody,
              started,
              op_id: body.op_id,
              history_id: body.op_id,
            }
            if (body.op_id) state.receipts.set(body.op_id, { op_id: body.op_id, result, recorded_at: NOW / 1000, expires: NOW / 1000 + 600 })
            return route.fulfill({ json: result })
          }
          if (['handled', 'mark handled', 'later', 'mark later'].includes(normalized)) {
            const action = normalized.includes('later') ? 'later' : 'handled'
            const targetPane = body.expected?.pane || body.focused_pane || '%5'
            const live = state.panes.find(item => item.id === targetPane)
            if (live && isSleepingPane(live)) {
              return route.fulfill({ status: 409, json: { ok: false, stale: true, kind: 'bad_target', error: 'Tab is asleep. Wake it first before sending.' } })
            }
            state.queueActions.push({ pane: targetPane, action, op_id: body.op_id, focused_pane: body.focused_pane, expected: body.expected })
            const result = {
              ok: true,
              kind: 'queue_action',
              action,
              write: true,
              status: 'answered',
              target: live ? targetOf(live) : { pane: targetPane, name: targetPane, thread: targetPane, ask_id: null },
              op_id: body.op_id,
              history_id: body.op_id,
            }
            if (body.op_id) state.receipts.set(body.op_id, { op_id: body.op_id, result, recorded_at: NOW / 1000, expires: NOW / 1000 + 600 })
            return route.fulfill({ json: result })
          }
          let targetPane = body.expected?.pane || body.focused_pane || '%4'
          let msgBody = raw
          if (body.confirm_token) {
            const info = state.confirmTokens.get(body.confirm_token)
            if (!info) return route.fulfill({ status: 409, json: { ok: false, error: 'Confirmation token invalid or replayed.' } })
            state.confirmTokens.delete(body.confirm_token)
            targetPane = info.pane
            msgBody = info.body
          } else {
            const atMatch = /^@(%\d+)\s+([\s\S]+)$/.exec(raw)
            if (atMatch) { targetPane = atMatch[1]; msgBody = atMatch[2] }
          }
          const live = state.panes.find(item => item.id === targetPane)
          if (live && isSleepingPane(live)) {
            return route.fulfill({ status: 409, json: { ok: false, stale: true, kind: 'bad_target', error: 'Tab is asleep. Wake it first before sending.' } })
          }
          state.sentMessages.push({
            session: targetPane,
            text: msgBody,
            op_id: body.op_id,
            confirm_token: body.confirm_token,
            focused_pane: body.focused_pane,
          })
          const result = {
            ok: true,
            kind: 'send',
            write: true,
            status: 'sent',
            target: live ? targetOf(live) : { pane: targetPane, name: targetPane, thread: targetPane, ask_id: null },
            body: msgBody,
            op_id: body.op_id,
            history_id: body.op_id,
          }
          if (body.op_id) state.receipts.set(body.op_id, { op_id: body.op_id, result, recorded_at: NOW / 1000, expires: NOW / 1000 + 600 })
          return route.fulfill({ json: result })
        }
        if (endpoint === 'command/record' && request.method() === 'POST') {
          const body = request.postDataJSON()
          state.commandRecords.push(body)
          return route.fulfill({ json: { ok: true, id: body.id || 'rec-1' } })
        }
        if (endpoint === 'command/receipt' && request.method() === 'GET') {
          const op = url.searchParams.get('op') || ''
          const receipt = state.receipts.get(op) || null
          return route.fulfill({ json: { found: Boolean(receipt), receipt } })
        }
        if (endpoint === 'command/auto' && request.method() === 'GET') {
          return route.fulfill({ json: base['command/auto'] })
        }
        if (endpoint === 'sleep' && request.method() === 'POST') {
          const body = request.postDataJSON()
          state.sleepCalls.push(body)
          return route.fulfill({ json: { pane: body.pane, state: 'awake' } })
        }
        if (endpoint === 'approval' && request.method() === 'POST') {
          state.approvals.push(request.postDataJSON())
          return route.fulfill({ json: { ok: true } })
        }
        if (endpoint === 'message' && request.method() === 'POST') {
          state.sentMessages.push(request.postDataJSON())
          return route.fulfill({ json: { ok: true } })
        }
        if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
        if (endpoint === 'sessions') {
          await sessionGate
          return route.fulfill({ json: { sessions: state.panes, default_thread: '%1' } })
        }
        if (endpoint === 'factory') {
          await factoryGate
          if (state.factory === 'down') return route.fulfill({ status: 502, json: { error: 'Bad gateway' } })
          state.factoryPoll++
          const facts = state.factory === 'empty' ? { now: NOW / 1000, tools: {}, deployed: [], commits: [] } : factoryData(state.moved)
          return route.fulfill({ json: { ...facts, history: state.history } })
        }
        if (endpoint === 'projects/backlog') return route.fulfill({ json: { text: state.factory === 'empty' ? '' : state.backlog } })
        if (endpoint === 'screen') return route.fulfill({ json: { text: screenText, session: url.searchParams.get('session'), agent: 'claude' } })
        if (endpoint.startsWith('chat')) return route.fulfill({ json: base.chat })
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        return route.fulfill({ json: base[endpoint] || {} })
      }
      if (!url.pathname.startsWith('/chat/')) return route.fulfill({ status: 404, body: '' })
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (!(file === path.join(DIST, 'index.html') || file.startsWith(DIST + path.sep))) return route.fulfill({ status: 404, body: '' })
      try { return route.fulfill({ body: await fs.readFile(file), contentType: mime[path.extname(file)] || 'application/octet-stream' }) } catch { return route.fulfill({ status: 404, body: '' }) }
    })
    await p.addInitScript(() => {
      if (!location.href.startsWith('http')) return
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      if (sessionStorage.getItem('factory-test-seeded')) return
      sessionStorage.setItem('factory-test-seeded', '1')
      localStorage.clear()
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'light', voiceOff: true, voiceSound: false, selected: '%1' }))
      localStorage.setItem('tether-factory-history', JSON.stringify({ B71: [{ phase: 'done', at: Date.now() }] }))
    })
  }

  try {
    if (SHOTS) await fs.mkdir(SHOTS, { recursive: true })
    browser = await getBrowser({ local: true })
    page = await browser.contexts()[0].newPage()
    await setupPage(page)

    const view = page.locator('dialog.factory')
    const waitApi = (method, endpoint, status = 200) => page.waitForResponse(
      r => new URL(r.url()).pathname.endsWith(`/api/${endpoint}`)
        && r.request().method() === method
        && r.status() === status,
    )
    const nextFrames = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    const overflow = () => page.evaluate(() => {
      const work = document.querySelector('.ff-view')
      return document.documentElement.scrollWidth > innerWidth || (work && work.scrollWidth > work.clientWidth + 1)
    })
    const sheetOverflow = () => page.evaluate(() => {
      const sheet = document.querySelector('.ff-sheet')
      const body = document.querySelector('.ff-sheet-body')
      return {
        doc: document.documentElement.scrollWidth > innerWidth,
        sheet: Boolean(sheet && sheet.scrollWidth > sheet.clientWidth + 1),
        body: Boolean(body && body.scrollWidth > body.clientWidth + 1),
      }
    })

    // 1. Loading -> Full-bleed dark Floor gantry
    await page.setViewportSize({ width: 1280, height: 800 })
    let showFactory
    factoryGate = new Promise(resolve => { showFactory = resolve })
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await view.locator('.ff-loading').waitFor()
    check('loading state shows', await view.locator('.ff-loading').isVisible())
    showFactory()
    await view.locator('.ff-gantry').waitFor()

    const floorBg = await view.evaluate(el => ({
      surface: el.dataset.surface,
      bg: getComputedStyle(el).backgroundColor,
      callsScrollbar: (() => { const c = el.querySelector('.ff-calls'); return c ? c.offsetHeight - c.clientHeight : 0 })(),
    }))
    check('Floor enters full-bleed night-shift dark (#0c1015) with zero call-strip scrollbar',
      floorBg.surface === 'gantry' && floorBg.bg === 'rgb(12, 16, 21)' && floorBg.callsScrollbar === 0, JSON.stringify(floorBg))
    check('six orthographic stations render left to right',
      JSON.stringify(await view.locator('.ff-stations > span:not(.ff-st-sp)').allInnerTexts()) === JSON.stringify(['TRIAGE', 'READY', 'BUILDING', 'REVIEW', 'DONE', 'ON HOLD']) ||
      JSON.stringify((await view.locator('.ff-stations > span:not(.ff-st-sp)').allInnerTexts()).map(s => s.toUpperCase())) === JSON.stringify(['TRIAGE', 'READY', 'BUILDING', 'REVIEW', 'DONE', 'ON HOLD']))
    check('deprecated browser history key is removed', await page.evaluate(() => localStorage.getItem('tether-factory-history')) === null)
    check('header counts show 2 blocked', /2\s*blocked/.test(await view.locator('.ff-counts').innerText()))
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-floor-1280.png') })

    // 1b. Dictate button visibility & a11y inside .ff-cmd-bar
    const dictateBtn = view.locator('.ff-cmd-bar').getByRole('button', { name: 'Dictate' })
    const dictateBox = await dictateBtn.boundingBox()
    check('Dictate button is visible, accessible, and >=24px in command bar',
      await dictateBtn.isVisible() && (await dictateBtn.getAttribute('aria-pressed')) === 'false'
      && Boolean(dictateBox && dictateBox.width >= 24 && dictateBox.height >= 24),
      JSON.stringify(dictateBox))

    // 2. Per-project selector + cross-project +1! alert badge
    await view.locator('.ff-proj-trigger').click()
    await view.locator('.ff-proj-menu').waitFor()
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-projmenu-1280.png') })
    await view.locator('.ff-proj-menu .ff-proj-opt', { hasText: 'Briskbot' }).click()
    check('filtering to Briskbot shows +1! alert badge for Tether blocked item',
      await view.locator('.ff-pt-alert').isVisible() && (await view.locator('.ff-pt-alert').innerText()).trim() === '+1!')
    await view.locator('.ff-proj-trigger').click()
    await view.locator('.ff-proj-menu .ff-proj-opt', { hasText: 'All projects' }).click()

    // 3. On-demand Filter drawer (hidden by default, filters cleanly)
    check('filter drawer hidden at rest', !(await view.locator('.ff-filter-drawer').isVisible()))
    await view.getByRole('button', { name: /View filters/ }).click()
    await view.locator('.ff-filter-drawer').waitFor()
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-filters-1280.png') })
    await view.locator('.ff-filter-drawer button', { hasText: 'Antigravity' }).click()
    check('Antigravity agent filter scopes floor to B9/Login fix', await view.locator('.ff-gantry .ff-ingot').count() === 1)
    await view.locator('.ff-reset-btn').click()
    await view.getByRole('button', { name: /View filters/ }).click()

    // 4. Framed translucent-scrim Answer Modal + real bound approval send + command/record
    await view.locator('.ff-calls .ff-call.is-blocked').first().click()
    await view.locator('.ff-scrim .ff-sheet').waitFor()
    check('Answer opens as framed floating card over translucent scrim', await view.locator('.ff-sheet.tone-blocked').isVisible())
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-answer-1280.png') })
    await Promise.all([
      waitApi('POST', 'approval'),
      waitApi('POST', 'command/record'),
      view.locator('.ff-ans-opt.is-primary').click(),
    ])
    await view.locator('.ff-scrim').waitFor({ state: 'detached' })
    check('clicking Yes sends bound approval payload and records command history',
      state.approvals.length === 1 && state.approvals[0].choice === 1 && state.commandRecords.length >= 1,
      JSON.stringify({ approvals: state.approvals, records: state.commandRecords.length }))

    // 5. Sound & Alerts Studio + Escape focus restore + Handled modal with interactive FactoryRulesPanel
    const soundBtn = view.getByRole('button', { name: /Sound alerts/ })
    await soundBtn.click()
    await view.locator('.ff-sheet', { hasText: 'Sound & alerts' }).waitFor()
    check('Sound studio moves focus inside modal sheet',
      await page.evaluate(() => Boolean(document.querySelector('.ff-sheet')?.contains(document.activeElement))))
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-sound-1280.png') })
    await view.locator('[aria-label="Sound alerts master switch"]').click()
    await view.locator('[data-test-sound="blocked"]').click()
    check('Sound studio logs test cue', await view.locator('.ff-log-list .ff-log-row').count() >= 1)
    await page.keyboard.press('Escape')
    await view.locator('.ff-scrim').waitFor({ state: 'detached' })
    check('Escape closes nested Sound modal without closing Factory and restores focus to trigger',
      await view.isVisible() && await soundBtn.evaluate(el => el === document.activeElement))

    const handledBtn = view.locator('.ff-dock-links button', { hasText: 'Handled for you' })
    await Promise.all([
      waitApi('GET', 'attention/log'),
      waitApi('GET', 'command/auto'),
      waitApi('GET', 'approval-rules'),
      handledBtn.click(),
    ])
    await view.locator('.ff-sheet', { hasText: 'Handled for you' }).waitFor()
    const autoSec = view.locator('.ff-sheet section[aria-label="Automation log"]')
    await autoSec.locator('.ff-auto-row').first().waitFor()
    const autoText = await autoSec.innerText()
    const autoRows = await autoSec.locator('.ff-auto-row').count()
    check('Handled modal renders AUTOMATION LOG with approval_rule applied and finished_with_proof seen entries',
      autoRows === 2
      && /Automation log\s*\(2\)/i.test(autoText)
      && autoText.includes('B191') && autoText.includes('approval_rule')
      && await autoSec.locator('.ff-auto-status.is-applied', { hasText: 'applied' }).isVisible()
      && autoText.includes('B188') && autoText.includes('finished_with_proof')
      && await autoSec.locator('.ff-auto-status.is-seen', { hasText: 'seen' }).isVisible(),
      autoText)
    const rulesSwitch = view.getByRole('switch', { name: 'Permission prompt rules' })
    await rulesSwitch.waitFor()
    check('Handled modal mounts Approval Rules panel off by default',
      (await rulesSwitch.getAttribute('aria-checked')) === 'false'
      && await view.locator('.ff-sheet', { hasText: 'Permission prompt rules are off' }).isVisible())
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-handled-rules-1280.png') })

    // 5b. FactoryRulesPanel interactive form validation, reserved-action refusal, safe add, and 1280px overflow
    await view.locator('.ff-sheet').getByRole('button', { name: 'Add rule' }).click()
    const rulesForm = view.locator('.ff-sheet form.ff-ans-form')
    await rulesForm.waitFor()
    const toolOpts = await rulesForm.getByLabel('Tool').locator('option').allInnerTexts()
    check('FactoryRulesPanel tool selector includes all 9 agent tools',
      ['Bash', 'exec_command', 'shell', 'run_command', 'Edit', 'Write', 'Read', 'WebFetch', 'MCP'].every(t => toolOpts.includes(t)),
      JSON.stringify(toolOpts))
    const patternInput = rulesForm.getByLabel('Exact pattern')
    const choiceInput = rulesForm.getByLabel('Choice')
    const submitRuleBtn = rulesForm.getByRole('button', { name: 'Add rule' })
    await patternInput.fill('   ')
    const blankPatternDisabled = await submitRuleBtn.isDisabled()
    await patternInput.fill('git status')
    await choiceInput.fill('')
    const blankChoiceDisabled = await submitRuleBtn.isDisabled()
    check('FactoryRulesPanel form disables submit when pattern or choice is blank',
      blankPatternDisabled && blankChoiceDisabled,
      JSON.stringify({ blankPatternDisabled, blankChoiceDisabled }))

    await patternInput.fill('git push --force')
    await choiceInput.fill('Yes')
    await Promise.all([
      waitApi('POST', 'approval-rules', 400),
      submitRuleBtn.click(),
    ])
    const reservedAlert = rulesForm.getByRole('alert')
    await reservedAlert.waitFor()
    check('FactoryRulesPanel refuses AGENTS.md reserved action and shows alert without adding rule',
      /Reserved action blocked \(AGENTS\.md\)/i.test(await reservedAlert.innerText())
      && state.approvalRules.rules.length === 0,
      await reservedAlert.innerText())

    const rulesFormOverflow1280 = await sheetOverflow()
    check('1280: HandledModal + FactoryRulesPanel Add rule form has zero horizontal overflow',
      !rulesFormOverflow1280.doc && !rulesFormOverflow1280.sheet && !rulesFormOverflow1280.body,
      JSON.stringify(rulesFormOverflow1280))

    await patternInput.fill('pnpm exec tsc --noEmit')
    await Promise.all([
      waitApi('POST', 'approval-rules', 200),
      submitRuleBtn.click(),
    ])
    await rulesForm.waitFor({ state: 'detached' })
    const addedRuleSwitch = view.locator('.ff-sheet').getByRole('switch', { name: 'Bash rule pnpm exec tsc --noEmit' })
    await addedRuleSwitch.waitFor()
    const rulesListOverflow1280 = await sheetOverflow()
    check('FactoryRulesPanel adds safe rule with static switch aria-label and zero 1280px overflow',
      state.approvalRules.rules.length === 1
      && (await addedRuleSwitch.getAttribute('aria-checked')) === 'true'
      && !rulesListOverflow1280.doc && !rulesListOverflow1280.sheet && !rulesListOverflow1280.body,
      JSON.stringify(rulesListOverflow1280))

    await page.keyboard.press('Escape')
    await view.locator('.ff-scrim').waitFor({ state: 'detached' })
    check('Escape closes Handled modal and restores focus to Handled for you trigger',
      await view.isVisible() && await handledBtn.evaluate(el => el === document.activeElement))

    // 6. Queue (Light/Dark theme + WCAG 2.1.4 focus-scoped shortcut), Goals + rename/Undo/409 conflict, Task + move override
    await view.locator('.ff-levels button', { hasText: 'Queue' }).click()
    await view.locator('#ff-h-queue').waitFor()
    await page.waitForFunction(() => getComputedStyle(document.querySelector('#ff-h-queue')).color === 'rgb(44, 43, 39)')
    const qStyle = await page.evaluate(() => {
      const dlg = document.querySelector('dialog.factory')
      const qbtn = document.querySelector('.ff-levels button[aria-pressed="true"]')
      return {
        surface: dlg.dataset.surface,
        listTheme: dlg.dataset.listTheme,
        h2Color: getComputedStyle(document.querySelector('#ff-h-queue')).color,
        rowColor: getComputedStyle(document.querySelector('.ff-row-open')).color,
        qbtnBg: getComputedStyle(qbtn).backgroundColor,
        qbtnColor: getComputedStyle(qbtn).color,
        hash: location.hash,
      }
    })
    check('Queue uses list surface, Tether light theme, and syncs #queue hash',
      qStyle.surface === 'list' && qStyle.listTheme === 'light'
      && qStyle.h2Color === 'rgb(44, 43, 39)' && qStyle.rowColor === 'rgb(44, 43, 39)'
      && qStyle.qbtnBg === 'rgb(44, 43, 39)' && qStyle.qbtnColor === 'rgb(247, 245, 240)'
      && qStyle.hash === '#queue', JSON.stringify(qStyle))
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-queue-light-1280.png') })

    // WCAG 2.1.4 focus-scoped shortcut: Y does nothing when row is NOT focused, acts when focused on a blocked row
    const approvalsBefore = state.approvals.length
    await page.keyboard.press('y')
    await nextFrames()
    check('WCAG 2.1.4: Y key does nothing when no Queue row is focused', state.approvals.length === approvalsBefore)
    await view.locator('[data-focus-task="B190"]').focus()
    await Promise.all([
      waitApi('POST', 'approval'),
      waitApi('POST', 'command/record'),
      page.keyboard.press('y'),
    ])
    check('WCAG 2.1.4: Y key approves focused blocked row', state.approvals.length === approvalsBefore + 1, JSON.stringify(state.approvals))

    // Goals inline rename + Undo toast restoring previous bay name + 409 conflict refresh
    await view.locator('.ff-levels button', { hasText: 'Goals' }).click()
    await view.locator('#ff-h-goals').waitFor()
    const origBayTitle = (await view.locator('.ff-goal-card h3').first().innerText()).trim()
    await view.locator('.ff-goal-card button', { hasText: 'Rename' }).first().click()
    await view.locator('.ff-rename-input').fill('Core Platform')
    await Promise.all([
      waitApi('POST', 'factory/goals'),
      page.keyboard.press('Enter'),
    ])
    await view.locator('.ff-goal-card h3', { hasText: 'Core Platform' }).waitFor()
    await view.locator('.ff-toast .ff-toast-undo').waitFor()
    check('Goals inline rename updates bay title and persists via POST factory/goals with Undo toast',
      await view.locator('.ff-goal-card h3', { hasText: 'Core Platform' }).isVisible()
      && state.goalCalls.some(c => c.action === 'rename' && c.name === 'Core Platform')
      && await view.locator('.ff-toast .ff-toast-undo').isVisible(),
      JSON.stringify(state.goalCalls))
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-goals-1280.png') })

    // Click Undo toast button -> restores previous bay name via reset_rename
    await Promise.all([
      waitApi('POST', 'factory/goals'),
      view.locator('.ff-toast .ff-toast-undo').click(),
    ])
    await view.locator('.ff-goal-card h3', { hasText: origBayTitle }).waitFor()
    check('Goals Undo toast click restores previous bay name via POST factory/goals',
      state.goalCalls.some(c => c.action === 'reset_rename')
      && (await view.locator('.ff-goal-card h3').first().innerText()).trim() === origBayTitle,
      JSON.stringify(state.goalCalls))

    // Simulate concurrent server edit -> POST returns 409 -> client fetches GET factory/goals and refreshes UI
    const renamedBayId = state.goalCalls.find(c => c.action === 'rename').bay_id
    state.goals.version += 1
    state.goals.renames[renamedBayId] = 'External Fleet'
    await view.locator('.ff-goal-card button', { hasText: 'Rename' }).first().click()
    await view.locator('.ff-rename-input').fill('Stale Local Rename')
    await Promise.all([
      waitApi('POST', 'factory/goals', 409),
      waitApi('GET', 'factory/goals', 200),
      page.keyboard.press('Enter'),
    ])
    await view.locator('.ff-goal-card h3', { hasText: 'External Fleet' }).waitFor()
    await view.locator('.ff-toast', { hasText: 'Goal bays changed elsewhere. Refreshed.' }).waitFor()
    check('Goals 409 conflict refreshes from GET factory/goals and shows conflict toast',
      await view.locator('.ff-goal-card h3', { hasText: 'External Fleet' }).isVisible()
      && !(await view.locator('.ff-goal-card h3', { hasText: 'Stale Local Rename' }).count()),
      await view.locator('.ff-toast').innerText())

    // Auto-label bays: calls POST factory/goals (suggest_labels), renders one-line summaries, preserves manual rename, supports Undo
    const autoLabelBtn = view.getByRole('button', { name: 'Auto-label bays' })
    await Promise.all([
      waitApi('POST', 'factory/goals'),
      autoLabelBtn.click(),
    ])
    await view.locator('.ff-goal-card .ff-goal-summary').first().waitFor()
    await view.locator('.ff-toast .ff-toast-undo').waitFor()
    const suggestCall = state.goalCalls.at(-1)
    const renamedCard = view.locator('.ff-goal-card', { hasText: 'External Fleet' })
    const briskCard = view.locator('.ff-goal-card', { hasText: 'BriskBot People' })
    check('Auto-label bays sends suggest_labels, renders summaries, and preserves manual bay rename',
      suggestCall?.action === 'suggest_labels' && Array.isArray(suggestCall?.bays) && suggestCall.bays.length >= 2
      && await renamedCard.locator('h3', { hasText: 'External Fleet' }).isVisible()
      && (await view.locator('.ff-goal-card h3', { hasText: 'Tether Core Floor' }).count()) === 0
      && await renamedCard.locator('.ff-goal-summary').isVisible()
      && /blocked on permission/i.test(await renamedCard.locator('.ff-goal-summary').innerText())
      && await briskCard.locator('h3', { hasText: 'BriskBot People' }).isVisible()
      && /blocked on permission/i.test(await briskCard.locator('.ff-goal-summary').innerText())
      && await view.locator('.ff-goals-head-actions .ff-chip', { hasText: 'llm' }).isVisible(),
      JSON.stringify({ suggestCall: suggestCall?.action, titles: await view.locator('.ff-goal-card h3').allInnerTexts() }))

    await Promise.all([
      waitApi('POST', 'factory/goals'),
      view.locator('.ff-toast .ff-toast-undo').click(),
    ])
    await page.waitForFunction(() => document.querySelectorAll('dialog.factory .ff-goal-card .ff-goal-summary').length === 0)
    check('Auto-label Undo calls clear_ai_labels while keeping manual rename intact',
      state.goalCalls.at(-1)?.action === 'clear_ai_labels'
      && await view.locator('.ff-goal-card h3', { hasText: 'External Fleet' }).isVisible()
      && (await view.locator('.ff-goal-card .ff-goal-summary').count()) === 0,
      JSON.stringify(state.goalCalls.at(-1)))

    // Open Task B71 -> verify commits, sweep, timeline, live screen, AND server task move override
    await view.locator('.ff-levels button', { hasText: 'Floor' }).click()
    await view.locator('.ff-gantry [data-key="task:B71"]').click()
    await view.locator('#ff-h-task').waitFor()
    check('Task view shows commit hash, server timeline, and #task-B71 hash',
      (await view.locator('.ff-task-view').innerText()).includes('4c1e9a0') &&
      JSON.stringify(await view.locator('.ff-timeline b').allInnerTexts()) === '["Inbox","Build"]' &&
      (await page.evaluate(() => location.hash)) === '#task-B71')

    const moveSel = view.getByLabel('Move to:')
    await Promise.all([
      waitApi('POST', 'factory/goals'),
      moveSel.selectOption('custom::release-cut'),
    ])
    await view.getByRole('button', { name: 'Remove override' }).waitFor()
    check('Task move override persists via POST factory/goals and displays Remove override',
      state.goalCalls.some(c => c.action === 'move' && c.task_id === 'B71' && c.bay_id === 'custom::release-cut')
      && (await view.locator('.ff-task-why').innerText()).includes('Moved by your override'),
      JSON.stringify(state.goalCalls))
    await Promise.all([
      waitApi('POST', 'factory/goals'),
      view.getByRole('button', { name: 'Remove override' }).click(),
    ])
    await view.getByRole('button', { name: 'Remove override' }).waitFor({ state: 'detached' })
    check('Remove override persists remove_move via POST factory/goals',
      state.goalCalls.some(c => c.action === 'remove_move' && c.task_id === 'B71'))

    await Promise.all([
      waitApi('GET', 'screen'),
      view.locator('.ff-tab-card button', { hasText: 'Live screen' }).first().click(),
    ])
    await view.locator('.ff-screen-pre').waitFor()
    check('Task view shows live read-only screen', (await view.locator('.ff-screen-pre').innerText()).includes('14 tests pass'))
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-task-1280.png') })
    await view.locator('.ff-levels button', { hasText: 'Floor' }).click()

    // 7. Bottom Friday + Command Bar (realistic focused_pane routing, B356 read-back + confirm_token, ambiguous queue_action)
    await view.locator('#ff-cmd-input').fill('? what needs me')
    await Promise.all([
      waitApi('POST', 'command/route'),
      waitApi('POST', 'command/record'),
      page.keyboard.press('Enter'),
    ])
    await view.locator('.ff-friday-sheet').waitFor()
    check('? status query routes read-only without sending to a pane',
      (await view.locator('.ff-friday-log').innerText()).includes('wait on you')
      && state.routedCommands.some(r => r.text === '? what needs me')
      && state.sentMessages.length === 0)
    await view.locator('.ff-friday-head button', { hasText: 'Hide' }).click()

    // 7b. Realistic focused_pane check: inside Task B190 (%5 waiting) focused_pane=%5 skips confirm,
    //     then after returning to Floor typing "yes" passes NO stale focused_pane and ALWAYS shows read-back confirm card!
    await view.locator('.ff-gantry [data-key="task:B190"]').click()
    await view.locator('#ff-h-task').waitFor()
    const sentBeforeFocused = state.sentMessages.length
    await view.locator('#ff-cmd-input').fill('ok')
    await Promise.all([
      waitApi('POST', 'command/route'),
      waitApi('POST', 'command/execute'),
      page.keyboard.press('Enter'),
    ])
    const focusedRoute = state.routedCommands.at(-1)
    check('Task view sends focused_pane for waiting pane and executes directly when needs_confirm is false',
      focusedRoute?.text === 'ok' && focusedRoute?.focused_pane === '%5'
      && state.sentMessages.length === sentBeforeFocused + 1
      && state.sentMessages.at(-1).session === '%5',
      JSON.stringify({ focusedRoute, sent: state.sentMessages.at(-1) }))

    await view.locator('.ff-levels button', { hasText: 'Floor' }).click()
    await view.locator('.ff-gantry').waitFor()
    const execBeforeFloorYes = state.executedCommands.length
    const sentBeforeFloorYes = state.sentMessages.length
    await view.locator('#ff-cmd-input').fill('yes')
    await Promise.all([
      waitApi('POST', 'command/route'),
      page.keyboard.press('Enter'),
    ])
    await view.locator('.ff-confirm-card').waitFor()
    await nextFrames()
    const floorYesRoute = state.routedCommands.at(-1)
    check('returning from Task view to Floor clears stale focused_pane so "yes" always shows read-back confirm card',
      floorYesRoute?.text === 'yes' && floorYesRoute?.focused_pane === undefined
      && (await view.locator('.ff-confirm-card').innerText()).includes('Dev servers (%5)')
      && state.executedCommands.length === execBeforeFloorYes
      && state.sentMessages.length === sentBeforeFloorYes,
      JSON.stringify({ floorYesRoute, execDiff: state.executedCommands.length - execBeforeFloorYes }))
    await Promise.all([
      waitApi('POST', 'command/record'),
      view.locator('.ff-confirm-card button', { hasText: 'Cancel' }).click(),
    ])
    await view.locator('.ff-confirm-card').waitFor({ state: 'detached' })

    const sentBeforeGuess = state.sentMessages.length
    await view.locator('#ff-cmd-input').fill('yes allow')
    await Promise.all([
      waitApi('POST', 'command/route'),
      page.keyboard.press('Enter'),
    ])
    await view.locator('.ff-confirm-card').waitFor()
    await nextFrames()
    check('guessed imperative opens B356 read-back confirm card without sending', state.sentMessages.length === sentBeforeGuess)
    await Promise.all([
      waitApi('POST', 'command/record'),
      view.locator('.ff-confirm-card button', { hasText: 'Cancel' }).click(),
    ])
    await view.locator('.ff-confirm-card').waitFor({ state: 'detached' })

    await view.locator('#ff-cmd-input').fill('approve')
    await Promise.all([
      waitApi('POST', 'command/route'),
      page.keyboard.press('Enter'),
    ])
    await view.locator('.ff-confirm-card').waitFor()
    await nextFrames()
    check('server-routed guessed reply shows readback before executing',
      (await view.locator('.ff-confirm-card').innerText()).includes('Dev servers (%5)') && state.sentMessages.length === sentBeforeGuess)
    await Promise.all([
      waitApi('POST', 'command/execute'),
      view.locator('.ff-confirm-card button', { hasText: 'Yes, send' }).click(),
    ])
    await view.locator('.ff-confirm-card').waitFor({ state: 'detached' })
    const approvedExec = state.executedCommands.at(-1)
    check('confirming executes via command/execute with op_id and confirm_token',
      Boolean(approvedExec?.op_id)
      && Boolean(approvedExec?.confirm_token)
      && state.sentMessages.length === sentBeforeGuess + 1
      && state.sentMessages.at(-1).session === '%5',
      JSON.stringify(approvedExec))

    const sentBeforeExplicit = state.sentMessages.length
    await view.locator('#ff-cmd-input').fill('@B71 check the deploy')
    await Promise.all([
      waitApi('POST', 'command/execute'),
      page.keyboard.press('Enter'),
    ])
    check('explicit @B71 sends bound message via command/execute with op_id',
      state.sentMessages.length === sentBeforeExplicit + 1
      && state.sentMessages.at(-1).session === '%4'
      && Boolean(state.sentMessages.at(-1).op_id),
      JSON.stringify(state.sentMessages.at(-1)))

    // 7c. Ambiguous handled / later candidate click executes queue_action (NOT @%N handled literal text send)
    for (const [cmd, candText, expectedPane, expectedTask] of [
      ['handled', 'Dev servers (%5)', '%5', 'B190'],
      ['later', 'BriskBot people (%6)', '%6', 'B168'],
    ]) {
      const sentBeforeAmb = state.sentMessages.length
      const queueBeforeAmb = state.queueActions.length
      await view.locator('#ff-cmd-input').fill(cmd)
      await Promise.all([
        waitApi('POST', 'command/route'),
        page.keyboard.press('Enter'),
      ])
      await view.locator('.ff-confirm-candidates').waitFor()
      await Promise.all([
        waitApi('POST', 'command/execute'),
        view.locator('.ff-confirm-candidates button', { hasText: candText }).click(),
      ])
      await view.locator('.ff-confirm-card').waitFor({ state: 'detached' })
      await view.locator('.ff-toast', { hasText: `Marked ${expectedTask} ${cmd}.` }).waitFor()
      const lastExec = state.executedCommands.at(-1)
      const lastQueue = state.queueActions.at(-1)
      check(`ambiguous "${cmd}" candidate click executes queue_action on ${expectedPane} (never literal @${expectedPane} ${cmd})`,
        state.queueActions.length === queueBeforeAmb + 1
        && lastQueue?.pane === expectedPane && lastQueue?.action === cmd
        && lastExec?.text === cmd && lastExec?.focused_pane === expectedPane && lastExec?.expected?.pane === expectedPane
        && state.sentMessages.length === sentBeforeAmb
        && (await view.locator('#ff-cmd-input').inputValue()) === '',
        JSON.stringify({ lastExec, lastQueue, input: await view.locator('#ff-cmd-input').inputValue() }))
    }

    // 7d. Confirming `start B192` executes POST command/execute (start_preview), displays "Started tab ..." toast, and refreshes sessions
    const startedBefore = state.startedTabs.length
    await view.locator('#ff-cmd-input').fill('start B192')
    await Promise.all([
      waitApi('POST', 'command/route'),
      page.keyboard.press('Enter'),
    ])
    await view.locator('.ff-confirm-card').waitFor()
    const startConfirmBtn = view.locator('.ff-confirm-card button', { hasText: 'Yes, start' })
    check('start B192 opens start_preview read-back confirmation card before starting a tab',
      (await view.locator('.ff-confirm-card').innerText()).includes('Start new tab: B192?')
      && await startConfirmBtn.isVisible()
      && state.startedTabs.length === startedBefore,
      await view.locator('.ff-confirm-card').innerText())
    await Promise.all([
      waitApi('POST', 'command/execute'),
      waitApi('GET', 'sessions'),
      startConfirmBtn.click(),
    ])
    await view.locator('.ff-confirm-card').waitFor({ state: 'detached' })
    const startToast = view.locator('.ff-toast', { hasText: 'Started tab B192 Touch pinch zoom.' })
    await startToast.waitFor()
    const startToastText = (await startToast.innerText()).trim()
    const startExec = state.executedCommands.at(-1)
    check('confirming start B192 executes start_preview, refreshes sessions, and shows "Started tab ..." toast',
      state.startedTabs.length === startedBefore + 1
      && startExec?.text === 'start B192' && Boolean(startExec?.op_id) && Boolean(startExec?.confirm_token)
      && startToastText.includes('Started tab B192 Touch pinch zoom.')
      && !/Sent to tab/i.test(startToastText),
      JSON.stringify({ startToastText, startExec, started: state.startedTabs.at(-1) }))

    // 8. Phase history write + 503 retry + X-Codex-Mobile header
    const deployReport = (status, count = 1) => page.waitForResponse(response => response.url().endsWith('/factory/history')
      && response.status() === status && reportsDeploy(response.request().postDataJSON()) && deployReports().length >= count, { timeout: 12000 })
    let saveRetry
    historyRetryGate = new Promise(resolve => { saveRetry = resolve })
    state.rejectHistory = true
    const rejected = deployReport(503)
    state.moved = true
    await rejected
    const accepted = deployReport(200, 2)
    saveRetry()
    await accepted
    const reports = deployReports()
    check('phase history retries after 503 with X-Codex-Mobile header',
      reports.length === 2 && reports.every(({ body, header }) => JSON.stringify(body) === '{"moves":[{"task":"B71","phase":"deploy"}]}' && header === '1'),
      JSON.stringify(reports))
    state.moved = false
    await waitApi('GET', 'factory')

    // 9. Worktree sweep strip on Floor
    const strip = view.locator('details.ff-sweep')
    check('sweep strip shows 3 findings closed by default', /Worktree sweep[\s\S]*3 findings/i.test(await strip.locator('summary').innerText()), await strip.locator('summary').innerText())
    await strip.locator('summary').click()
    check('sweep strip expands to 3 lines', await strip.locator('.ff-sweep-list li').count() === 3)
    await strip.locator('summary').click()

    // 9a. Buffered live updates bar: typing in #ff-cmd-input holds incoming poll changes until Show is clicked
    await view.locator('#ff-cmd-input').fill('working on draft')
    const bufferedSessions = page.waitForResponse(async r => {
      if (!new URL(r.url()).pathname.endsWith('/api/sessions') || r.status() !== 200) return false
      const json = await r.json().catch(() => null)
      return Boolean(json?.sessions?.some(s => s.id === '%15'))
    })
    state.panes = [...panes, pane('%15', 'Buffered check', { state: 'Working' })]
    await bufferedSessions
    await view.locator('.ff-updates-bar').waitFor({ timeout: 10000 })
    const barText = await view.locator('.ff-updates-bar').innerText()
    check('buffered live updates bar holds incoming poll updates while typing',
      /new updates? ready/i.test(barText) && !(await view.locator('.ff-gantry').innerText()).includes('Buffered check'),
      barText)
    await view.locator('.ff-updates-bar button', { hasText: 'Show' }).click()
    await view.locator('.ff-updates-bar').waitFor({ state: 'detached' })
    check('clicking Show flushes buffered live updates immediately',
      (await view.locator('.ff-work').innerText()).includes('Buffered check'))
    await view.locator('#ff-cmd-input').fill('')
    state.panes = panes

    // 9b. Cold URL deep link #task-B71 opens Factory directly on Task B71
    await page.goto('about:blank')
    await page.goto(`${ORIGIN}/chat/#task-B71`)
    await view.locator('#ff-h-task').waitFor({ timeout: 10000 })
    check('URL deep link #task-B71 opens directly into Task B71',
      (await view.locator('#ff-h-task').innerText()).includes('B71')
      && (await page.evaluate(() => location.hash)) === '#task-B71')

    // 9c. Escape after blurring #ff-cmd-input has no Escape deadlock (Task -> Floor -> Filter blur/close -> Factory close)
    await view.locator('#ff-cmd-input').focus()
    await page.keyboard.press('Escape')
    const afterBlur = await page.evaluate(() => ({
      activeTag: document.activeElement?.tagName,
      isFactoryDialog: document.activeElement?.matches?.('dialog.factory') ?? false,
      inCmd: document.activeElement?.id === 'ff-cmd-input',
    }))
    check('Escape blurs #ff-cmd-input onto dialog.factory (not document.body) and stays on Task view',
      !afterBlur.inCmd && afterBlur.isFactoryDialog && await view.locator('#ff-h-task').isVisible(),
      JSON.stringify(afterBlur))
    await page.keyboard.press('Escape')
    await view.locator('.ff-gantry').waitFor()
    check('second Escape after blurring input exits Task view to Floor without deadlock',
      await view.locator('.ff-gantry').isVisible()
      && await page.evaluate(() => Boolean(document.activeElement?.matches?.('dialog.factory'))))

    const filterBtn = view.getByRole('button', { name: /View filters/ })
    await filterBtn.click()
    await view.locator('#ff-quick-filter').waitFor()
    await page.keyboard.press('Escape')
    check('Escape inside #ff-quick-filter blurs to View filters trigger without closing drawer yet',
      await view.locator('.ff-filter-drawer').isVisible()
      && await filterBtn.evaluate(el => el === document.activeElement))
    await page.keyboard.press('Escape')
    await view.locator('.ff-filter-drawer').waitFor({ state: 'detached' })
    check('second Escape closes Filter drawer and keeps focus on View filters trigger',
      await view.isVisible() && await filterBtn.evaluate(el => el === document.activeElement))

    await page.keyboard.press('Escape')
    await view.waitFor({ state: 'detached' })
    check('Escape on Floor closes Factory and clears Factory URL hash', (await page.evaluate(() => location.hash)) === '')

    // 9c-2. Desktop left rail (1280px) visibly shows Factory button right next to Board and clicking it opens Factory Floor
    const railFactoryBtn = page.locator('nav.app-rail button[aria-label^="Factory view"]')
    const railBoardBtn = page.locator('nav.app-rail button[aria-label^="Work board"]')
    await railFactoryBtn.waitFor({ state: 'visible' })
    await railBoardBtn.waitFor({ state: 'visible' })
    const railOrder = await page.locator('nav.app-rail .desktop-rail-scroll .desktop-rail-label').allInnerTexts()
    const railFactoryBox = await railFactoryBtn.boundingBox()
    check('Desktop left rail (1280px) shows Factory button right next to Board',
      railOrder.indexOf('Board') >= 0
      && railOrder.indexOf('Factory') === railOrder.indexOf('Board') + 1
      && Boolean(railFactoryBox && railFactoryBox.width >= 24 && railFactoryBox.height >= 24),
      JSON.stringify({ railOrder, railFactoryBox }))
    await railFactoryBtn.click()
    await view.locator('.ff-gantry').waitFor()
    check('Clicking Factory button in desktop left rail opens Factory Floor', await view.locator('.ff-gantry').isVisible())
    await view.getByRole('button', { name: 'Close the Factory view' }).click()
    await view.waitFor({ state: 'detached' })

    // 9d. B577 Sleeping tab: Wake button in TaskView + @<sleeping> refusal (no /command/execute or /message fired)
    const sleepingPane = pane('%13', 'Sleepy refactor', {
      agent: 'shell',
      state: 'Idle',
      writable: false,
      thread: null,
      sleeping: {
        agent: 'claude',
        thread: 'sleep-thread-13',
        slept_at: Math.floor(NOW / 1000) - 3600,
        freed_mb: 512,
      },
    })
    state.panes = [...panes, sleepingPane]
    state.backlog = `${backlog}\n## tether\n- [ ] Sleepy refactor #B195\n  - Doing: claude · pane %13`
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await view.locator('.ff-gantry').waitFor()
    await view.locator('.ff-gantry [data-key="task:B195"]').click()
    await view.locator('#ff-h-task').waitFor()
    const sleepyCard = view.locator('.ff-tab-card').first()
    const wakeBtn = sleepyCard.getByRole('button', { name: 'Wake' })
    check('B577 sleeping tab shows Wake button, sleeping agent chip, and omits Live screen / Reply in bar',
      await wakeBtn.isVisible() && await wakeBtn.isEnabled()
      && (await sleepyCard.innerText()).includes('Worker · claude')
      && (await sleepyCard.getByRole('button', { name: 'Live screen' }).count()) === 0
      && (await sleepyCard.getByRole('button', { name: 'Reply in bar' }).count()) === 0,
      await sleepyCard.innerText())

    const execBeforeSleep = state.executedCommands.length
    const sentBeforeSleep = state.sentMessages.length
    await view.locator('#ff-cmd-input').fill('@%13 hi')
    check('command bar route hint warns sleeping tab must be woken first',
      /asleep.*wake/i.test(await view.locator('.ff-route').innerText()),
      await view.locator('.ff-route').innerText())
    await page.keyboard.press('Enter')
    await view.locator('.ff-friday-sheet').waitFor()
    await view.locator('.ff-toast', { hasText: 'Tab is asleep. Wake it first before sending.' }).waitFor()
    await nextFrames()
    check('typing @%13 hi refuses sleeping tab with wake-first message and fires neither command/execute nor message',
      (await view.locator('.ff-friday-log').innerText()).includes('Tab is asleep. Wake it first before sending.')
      && state.executedCommands.length === execBeforeSleep
      && state.sentMessages.length === sentBeforeSleep,
      JSON.stringify({ execDiff: state.executedCommands.length - execBeforeSleep, sentDiff: state.sentMessages.length - sentBeforeSleep }))

    await Promise.all([
      waitApi('POST', 'sleep'),
      wakeBtn.click(),
    ])
    await view.locator('.ff-status-banner').waitFor()
    check('clicking Wake sends POST sleep wake for sleeping pane thread',
      state.sleepCalls.some(c => c.action === 'wake' && c.pane === '%13' && c.thread === 'sleep-thread-13'),
      JSON.stringify(state.sleepCalls))

    // 9e. Antigravity showWhole approval card in AnswerModal (full prompt details, no truncation, no quick Yes)
    const showWholeText = [
      'Run this command?',
      '$ python3 scripts/migrate_sessions.py --dry-run --verbose',
      'Working directory: /srv/tether/server',
      'Affects 3 local config files.',
    ].join('\n')
    state.panes = panes.map(item => item.id !== '%9' ? item : pane('%9', 'Login fix', {
      agent: 'antigravity',
      agent_channel: 'acp',
      state: 'Approval',
      since: Math.floor(NOW / 1000) - 180,
      needs: { kind: 'approval', text: 'Run this command?' },
      approval: {
        id: 'ap-9-agy',
        actionable: true,
        showWhole: true,
        text: showWholeText,
        options: [{ id: 1, text: 'Yes, run command' }, { id: 2, text: 'Reject' }],
      },
    }))
    state.backlog = backlog
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await view.locator('.ff-gantry').waitFor()
    const agyCall = view.locator('.ff-calls .ff-call.is-blocked', { hasText: 'Login fix' })
    await agyCall.click()
    await view.locator('.ff-scrim .ff-sheet.tone-blocked').waitFor()
    const agyCode = view.locator('.ff-ans-code')
    await agyCode.waitFor()
    const agyMetrics = await agyCode.evaluate(el => {
      const r = el.getBoundingClientRect()
      return {
        text: el.textContent || '',
        width: r.width,
        height: r.height,
        scrollWidth: el.scrollWidth,
        clientWidth: el.clientWidth,
        scrollHeight: el.scrollHeight,
        clientHeight: el.clientHeight,
      }
    })
    const agySheetOverflow = await sheetOverflow()
    check('Antigravity showWhole AnswerModal renders all prompt details cleanly without cutting off or offering quick Yes',
      agyMetrics.text.includes('migrate_sessions.py --dry-run --verbose')
      && agyMetrics.text.includes('Working directory: /srv/tether/server')
      && agyMetrics.text.includes('Affects 3 local config files.')
      && agyMetrics.height > 40
      && agyMetrics.scrollWidth <= agyMetrics.clientWidth + 1
      && agyMetrics.scrollHeight <= agyMetrics.clientHeight + 1
      && !agySheetOverflow.doc && !agySheetOverflow.sheet && !agySheetOverflow.body
      && (await view.locator('.ff-ans-opt', { hasText: /yes/i }).count()) === 0
      && await view.locator('.ff-ans-opt', { hasText: 'Reject' }).isVisible()
      && await view.locator('.ff-ans-foot').getByRole('button', { name: 'Open tab' }).isVisible(),
      JSON.stringify({ agyMetrics, agySheetOverflow }))
    await page.keyboard.press('Escape')
    await view.locator('.ff-scrim').waitFor({ state: 'detached' })
    check('Escape closes Antigravity AnswerModal and restores focus to call pill',
      await view.isVisible() && await agyCall.evaluate(el => el === document.activeElement))
    state.panes = panes

    // 10. Error / stale / empty states
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await view.locator('.ff-gantry').waitFor()
    state.factory = 'down'
    await view.locator('.ff-stale').waitFor({ timeout: 12000 })
    check('server error keeps data with honest stale alert',
      /Could not refresh factory data:.*Bad gateway/i.test(await view.locator('.ff-stale').innerText())
      && (await view.locator('.ff-stale').getAttribute('role')) === 'alert',
      await view.locator('.ff-stale').innerText())
    state.factory = 'empty'; state.panes = []
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await view.locator('.ff-empty-card', { hasText: 'No work on the floor' }).waitFor({ timeout: 15000 })
    check('empty state renders cleanly', true)
    state.factory = 'ok'; state.panes = panes

    // 11. Urgent ask stays suppressed while Factory is open, opens deck when Factory closes
    state.panes = [...panes, pane('%10', 'Asks now', { ask: { pane: '%10', thread: '%10', since: NOW / 1000 - 60, next: 'Check deploy?', kind: 'question', opened: false, snoozed_until: null, urgent: true } })]
    const initialUrgentSessions = waitApi('GET', 'sessions')
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await initialUrgentSessions
    await view.locator('.ff-gantry').waitFor()
    await view.locator('.ff-calls', { hasText: 'Asks now' }).waitFor()
    await waitApi('GET', 'sessions')
    await nextFrames()
    check('urgent ask does not open deck over Factory', !(await page.locator('#deck-title').isVisible()))
    await view.getByRole('button', { name: 'Close the Factory view' }).click()
    await page.locator('#deck-title').waitFor({ timeout: 10000 })
    check('urgent ask opens deck after Factory closes', true)
    state.panes = panes

    // 12. Responsive checks (320px, 390px, 1024px, 1280px, 1920px): zero overflow, >=24px buttons, + 320px Handled/Rules overflow
    for (const [width, height] of [[320, 640], [390, 844], [1024, 768], [1280, 800], [1920, 1080]]) {
      await page.setViewportSize({ width, height })
      await page.goto(`${ORIGIN}/chat/?go=factory`)
      await view.locator(width >= 1024 ? '.ff-gantry' : '.ff-bay-list').waitFor()
      check(`${width}: no sideways scroll on Floor`, !(await overflow()))
      const small = await page.evaluate(() => [...document.querySelectorAll('dialog.factory button')]
        .filter(el => el.getClientRects().length && !el.disabled)
        .map(el => el.getBoundingClientRect())
        .filter(r => r.width < 24 || r.height < 24).length)
      check(`${width}: every active button is 24 px or more`, small === 0, `${small} small`)
      if (width === 320) {
        await Promise.all([
          waitApi('GET', 'attention/log'),
          waitApi('GET', 'command/auto'),
          waitApi('GET', 'approval-rules'),
          view.locator('.ff-dock-links button', { hasText: 'Handled for you' }).click(),
        ])
        await view.locator('.ff-sheet').getByRole('switch', { name: 'Bash rule pnpm exec tsc --noEmit' }).waitFor()
        await view.locator('.ff-sheet section[aria-label="Automation log"] .ff-auto-row').first().waitFor()
        const rulesList320 = await sheetOverflow()
        await view.locator('.ff-sheet').getByRole('button', { name: 'Add rule' }).click()
        await view.locator('.ff-sheet form.ff-ans-form').waitFor()
        const rulesForm320 = await sheetOverflow()
        check('320: HandledModal + FactoryRulesPanel (rule list and Add rule form) have zero horizontal overflow',
          !rulesList320.doc && !rulesList320.sheet && !rulesList320.body
          && !rulesForm320.doc && !rulesForm320.sheet && !rulesForm320.body,
          JSON.stringify({ rulesList320, rulesForm320 }))
        await page.keyboard.press('Escape')
        await view.locator('.ff-scrim').waitFor({ state: 'detached' })
      }
      if (SHOTS && (width === 320 || width === 390 || width === 1024)) {
        await page.screenshot({ path: path.join(SHOTS, `v2-floor-${width}.png`) })
      }
      if (width === 320 || width === 1280) {
        await view.locator('.ff-levels button', { hasText: 'Queue' }).click()
        await view.locator('#ff-h-queue').waitFor()
        if ((await view.getAttribute('data-list-theme')) !== 'dark') {
          await view.getByRole('button', { name: 'View options' }).click()
          await view.locator('.ff-more-menu button', { hasText: 'List theme' }).click()
          await page.waitForFunction(() => document.querySelector('dialog.factory')?.getAttribute('data-list-theme') === 'dark')
        }
        check(`${width}: no sideways scroll on Queue`, !(await overflow()))
        if (width === 1280) {
          const qLayout = await page.evaluate(() => {
            const main = document.querySelector('dialog.factory .ff-q-main')?.getBoundingClientRect()
            const backlog = document.querySelector('dialog.factory .ff-q-backlog')?.getBoundingClientRect()
            const rows = document.querySelectorAll('dialog.factory .ff-backlog-row').length
            return {
              twoCols: Boolean(main && backlog && backlog.left >= main.right - 2 && Math.abs(backlog.top - main.top) < 40),
              rows,
              hasFillerText: (document.querySelector('dialog.factory .ff-q-backlog')?.textContent || '').includes('open item, no tab works on it'),
            }
          })
          check('1280: Queue uses 2-column desktop grid with compact backlog rows (no filler text)',
            qLayout.twoCols && qLayout.rows > 0 && !qLayout.hasFillerText, JSON.stringify(qLayout))
        }
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `v2-queue-dark-${width}.png`) })
      }
    }

    // 13. Installed PWA window-controls-overlay: header clears macOS traffic lights (left=96) and right controls (right=118)
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'windowControlsOverlay', {
        configurable: true,
        value: {
          visible: true,
          getTitlebarAreaRect: () => ({ x: 96, y: 0, width: window.innerWidth - 96 - 118, height: 42, top: 0, left: 96, right: window.innerWidth - 118, bottom: 42 }),
          addEventListener() {},
          removeEventListener() {},
        },
      })
    })
    await page.setViewportSize({ width: 1280, height: 800 })
    await page.goto(`${ORIGIN}/chat/?go=factory`)
    await view.locator('.ff-gantry').waitFor()
    const wcoRects = await page.evaluate(() => {
      const dialog = document.querySelector('dialog.factory')
      const brand = dialog?.querySelector('.ff-brand h1')?.getBoundingClientRect()
      const closeBtn = dialog?.querySelector('button[aria-label="Close the Factory view"]')?.getBoundingClientRect()
      const tools = [...(dialog?.querySelectorAll('.ff-top button') || [])].map(b => {
        const r = b.getBoundingClientRect()
        return { label: b.getAttribute('aria-label') || b.textContent?.trim(), left: Math.round(r.left), right: Math.round(r.right) }
      })
      return {
        attr: dialog?.getAttribute('data-wco'),
        brandLeft: brand ? Math.round(brand.left) : 0,
        closeRight: closeBtn ? Math.round(closeBtn.right) : 9999,
        allClear: tools.every(t => t.left >= 95 && t.right <= 1280 - 117),
      }
    })
    check('PWA window-controls-overlay keeps Factory header clear of traffic lights and right window controls',
      wcoRects.attr === 'true' && wcoRects.brandLeft >= 96 && wcoRects.closeRight <= 1280 - 118 + 1 && wcoRects.allClear,
      JSON.stringify(wcoRects))
    if (SHOTS) await page.screenshot({ path: path.join(SHOTS, 'v2-wco-1280.png') })

    check('no page errors', !pageErrors.length, pageErrors.join('\n'))
  } catch (error) {
    failed++
    console.log(`FAIL ${error.stack}`)
    if (pageErrors.length) console.log(pageErrors.join('\n'))
  } finally {
    await page?.close().catch(() => {})
    await browser?.close().catch(() => {})
  }
  console.log(failed ? `factory ui: ${failed} failed` : 'factory ui: ok')
  process.exitCode = failed ? 1 : 0
}
main()
