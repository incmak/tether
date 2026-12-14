"""HTTP routes and watch-runner hooks for standing outcomes (/mobile/api/outcomes).

server.py verifies sign-in, Origin, X-Codex-Mobile, and (for agent CLI calls)
loopback hook credentials + caller_pane before calling post().
Browser requests may edit outcome definitions, toggle linked watches on/off,
remove outcomes, and start an outcome tab. Only agent CLI requests from a live
Tether tab may register or replace watch shell commands.
"""
from contextlib import nullcontext
import logging
import os
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

import audit
import delegate
import groups
import outcomes
import paths
import prefs_sync
import projects
import undo
import watches

LOG = logging.getLogger(__name__)
PATH = outcomes.PATH
AGENTS = ('claude', 'codex', 'antigravity')


def handles(path):
    return path.split('?', 1)[0] == PATH


def _live_panes(entries, tmux, current_tmux):
    if not tmux or tmux != current_tmux:
        return {}
    return {row['id']: row for row in entries}


def _live_watch_owner(watch, live_panes, current_tmux):
    if not watch or not current_tmux or watch.get('tmux') != current_tmux or watch.get('state') == 'parked':
        return None
    entry = live_panes.get(watch.get('pane'))
    if entry is None or entry.get('sleeping') or entry.get('dead'):
        return None
    return entry


def _enrich(outcome, watch_map, live_panes, current_tmux):
    row = dict(outcome)
    wid = outcome.get('watch_id')
    watch = watch_map.get(wid) if wid else None
    if watch is not None:
        pane = watch.get('pane')
        entry = _live_watch_owner(watch, live_panes, current_tmux)
        alive = entry is not None
        pane_name = ''
        if entry:
            pane_name = entry.get('pane_name') or entry.get('agent_name') or entry.get('label') or ''
        row['watch'] = {
            'id': watch['id'],
            'name': watch['name'],
            'cmd': watch['cmd'],
            'cwd': watch['cwd'],
            'pane': pane,
            'agent': watch['agent'],
            'enabled': watch['enabled'],
            'state': watch['state'],
            'last_event_at': watch['last_event_at'],
            'last_wake_at': watch['last_wake_at'],
            'delivered': watch['delivered'],
            'written': watch['written'],
            'last_error': watch['last_error'],
            'spool': watch['spool'],
            'tab_alive': alive,
            'pane_name': pane_name,
        }
    else:
        row['watch'] = None
    return row


def _caller_context(entry, scope, run):
    """Resolve the caller tab's project ID or stack project ID."""
    session_id = entry.get('tmux_session')
    if not session_id:
        raise outcomes.OutcomeError('Could not determine this tab\'s tmux session.', 503)
    if scope == 'stack':
        sid, group = groups.group_of_pane(entry['id'], run)
        if not group:
            raise outcomes.OutcomeError('This tab is not in a stack. Move it into a stack or use --scope project.')
        pid = groups.context(sid, group['id'], run)
        return pid, 'stack'
    pid, _ = projects.session_project(session_id, run)
    return pid, 'project'


def _caller_project_ids(entry, run):
    """Return all project bundle IDs relevant to this tab: its session project and (if in a stack) its stack project."""
    ids = []
    session_id = entry.get('tmux_session')
    if session_id:
        pid, _ = projects.session_project(session_id, run, create=False)
        if pid:
            ids.append(pid)
    try:
        sid, group = groups.group_of_pane(entry['id'], run)
        if group and group.get('project'):
            ids.append(group['project'])
    except (OSError, subprocess.SubprocessError, groups.GroupError):
        pass
    return ids


def find_place(project_id, run=subprocess.run):
    """Find (session_id, group_id) for a project or stack bundle ID in live tmux, or None."""
    shown = run([paths.TMUX, 'list-sessions', '-F', '#{session_id}\t#{@project}\t#{@groups}'],
                capture_output=True, text=True, timeout=5)
    if shown.returncode:
        return None
    for line in shown.stdout.splitlines():
        parts = line.split('\t', 2)
        if len(parts) < 2:
            continue
        sid = parts[0]
        pid = parts[1]
        raw_groups = parts[2] if len(parts) == 3 else ''
        if pid == project_id:
            return sid, ''
        for group in groups.parse(raw_groups):
            if group.get('project') == project_id:
                return sid, group['id']
    return None


def _pick_anchor(entries, session_id, group_id):
    tabs = [row for row in entries if row.get('tmux_session') == session_id and not row.get('sleeping')]
    if not tabs:
        return None
    agents = [row for row in tabs if row.get('agent') in AGENTS and not row.get('role') and not row.get('helper')]
    if group_id:
        in_group = [row for row in agents if (row.get('group') or '') == group_id]
        if in_group:
            return in_group[0]
    return agents[0] if agents else tabs[0]


def _start_tab_for_outcome(outcome, *, expected_place=None, entries_fn, folder_of, run, lock,
                           watch=None, adopted=False, events_text=None, by_user=False,
                           detached=False, agent_override=None, changed=None):
    """Resolve the stored outcome's live project/stack, recheck under lock, and launch the outcome tab."""
    place = find_place(outcome['project'], run=run)
    if place is None:
        raise outcomes.OutcomeError('No live tmux session holds this outcome.', 404)
    if expected_place is not None and place != expected_place:
        raise outcomes.OutcomeError('That project or stack moved. Reload and try again.', 409)
    session_id, group_id = place
    guard = lock if lock is not None else nullcontext()
    with guard:
        # Recheck destination and live anchor under SEND_LOCK so a concurrent move cannot misroute launch.
        live_place = find_place(outcome['project'], run=run)
        if live_place != (session_id, group_id):
            raise outcomes.OutcomeError('That project or stack moved before the tab started. Try again.', 409)
        live_entries = entries_fn()
        anchor = _pick_anchor(live_entries, session_id, group_id)
        if anchor is None:
            raise outcomes.OutcomeError('That session has no live tab to start from.', 409)
        agent = agent_override or outcome.get('agent') or (anchor.get('agent') if anchor.get('agent') in AGENTS else 'claude')
        if agent not in AGENTS:
            agent = 'claude'
        folder = outcome.get('cwd') or folder_of(anchor) or str(prefs_sync.session_folder())
        if not folder or not os.path.isdir(folder):
            folder = str(paths.HOME)
        prompt = outcomes.tab_prompt(outcome, watch=watch, adopted=adopted, events_text=events_text)
        tab_title = f"{outcome['id']} {outcome['title']}"[:40]
        request = {'agent': agent, 'message': prompt, 'name': tab_title, 'session': anchor['id'], 'thread': anchor.get('thread')}
        delegate.validate(request, live_entries)
        pane, name = delegate.start(anchor, request, folder, run=run, cwd=folder,
                                    group=group_id or '', name=tab_title, by_user=by_user, detached=detached,
                                    **({'entries': live_entries} if agent == 'antigravity' else {}))
        try:
            run([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_icon', 'target'],
                capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
    if changed is not None:
        changed()
    return pane, name, agent


def get(handler, *, store, watch_store, entries, tmux_id):
    try:
        parts = urlsplit(handler.path)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        project = query.get('project')
        items = store.list(project=project)
        all_watches = {row['id']: row for row in watch_store.list()}
        tmux_before = tmux_id()
        all_entries = entries()
        tmux_after = tmux_id()
        current_tmux = tmux_after if tmux_before and tmux_before == tmux_after else None
        live = _live_panes(all_entries, current_tmux, current_tmux)
        enriched = [_enrich(item, all_watches, live, current_tmux) for item in items]
        handler.respond(200, {'outcomes': enriched})
    except outcomes.OutcomeError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (OSError, ValueError):
        LOG.exception('Could not read outcomes')
        handler.respond(500, {'error': 'Could not read Tether outcomes.'})


def _watch_by_id(watch_store, watch_id):
    return next((row for row in watch_store.list() if row['id'] == watch_id), None) if watch_id else None


def _sync_watch_link(watch_store, old_watch_id, new_watch_id, outcome_id, owner=None):
    if new_watch_id:
        watch_store.set_outcome(new_watch_id, outcome_id, owner=owner)
    if old_watch_id and old_watch_id != new_watch_id:
        try:
            watch_store.set_outcome(old_watch_id, None, expected_outcome=outcome_id)
        except watches.Refused:
            pass


def _reconcile_attach_failure(store, watch_store, prev_record, *, new_watch_id, created_wid,
                              owner, remove_old, adopt, enable, restore_cwd, actor):
    """Restore or finish a two-store attach after a pre- or post-replace write failure."""
    oid = prev_record['id']
    old_watch_id = prev_record.get('watch_id')
    try:
        current_outcome = store.get(oid)
    except Exception:
        LOG.exception('Could not inspect outcome %s after failed attach', oid)
        return
    persisted_wid = current_outcome.get('watch_id') if current_outcome else None
    if new_watch_id is None and created_wid is not None:
        new_watch_id = created_wid
    new_watch = _watch_by_id(watch_store, new_watch_id) if new_watch_id else None
    new_watch_linked = (
        new_watch is not None
        and new_watch.get('outcome_id') == oid
        and (not enable or bool(new_watch.get('enabled')))
        and (not adopt or (owner is not None and watches._owned(new_watch, owner)))
    )

    if new_watch_id and persisted_wid == new_watch_id and new_watch_linked:
        return

    if new_watch_id and persisted_wid == new_watch_id and not new_watch_linked:
        try:
            store.revert_watch(
                oid, expected_watch_id=new_watch_id, watch_id=old_watch_id,
                cwd=prev_record.get('cwd') if restore_cwd else None,
                agent=prev_record.get('agent'),
            )
            persisted_wid = old_watch_id
        except Exception:
            LOG.exception('Could not restore outcome %s after failed attach', oid)
            try:
                after_restore = store.get(oid)
                persisted_wid = after_restore.get('watch_id') if after_restore else None
            except Exception:
                LOG.exception('Could not re-read outcome %s after failed restore', oid)
                return
            if persisted_wid == new_watch_id:
                try:
                    watch_store.link_outcome(new_watch_id, oid, owner=owner, adopt=adopt,
                                             remove_old_id=old_watch_id if remove_old else None,
                                             enable=enable, actor=actor)
                except Exception:
                    LOG.exception('Could not reconcile watch %s with outcome %s', new_watch_id, oid)
                return

    if created_wid and created_wid != persisted_wid and _watch_by_id(watch_store, created_wid) is not None:
        try:
            _release_watch(watch_store, created_wid, oid, keep_watch=False, actor=actor)
        except Exception:
            LOG.exception('Could not remove uncommitted watch %s after failed attach to %s', created_wid, oid)


def _release_watch(watch_store, watch_id, outcome_id, *, keep_watch, actor=None):
    if not watch_id:
        return False
    existing = _watch_by_id(watch_store, watch_id)
    if existing is None:
        return False
    # Never remove or unlink a watch claimed by a different outcome.
    if existing.get('outcome_id') not in (None, outcome_id):
        return False
    if keep_watch:
        try:
            watch_store.set_outcome(watch_id, None, expected_outcome=outcome_id)
        except watches.Refused:
            pass
        return False
    try:
        watch_store.act({'id': watch_id}, 'remove', None, actor=actor)
        return True
    except watches.Refused:
        return False


def post(handler, body, actor, *, store, watch_store, tmux, tmux_id, entries, cwd, lock,
         run=subprocess.run, now=time.time, changed=None):
    """Call only after HTTP write checks and checked_actor."""
    try:
        action = body.get('action')
        if not isinstance(action, str):
            raise outcomes.OutcomeError('Choose an outcome action.')
        pane = actor.get('pane')
        tmux_before = tmux_id()
        all_entries = entries()
        tmux_after = tmux_id()
        current_tmux = tmux_after if tmux_before and tmux_before == tmux_after else None
        live = _live_panes(all_entries, current_tmux, current_tmux)

        if pane is None:
            # Browser request: never accept watch_cmd to execute arbitrary shell scripts.
            if 'watch_cmd' in body:
                raise outcomes.OutcomeError('Only an agent tab can set a watch shell command.', 403)
            if action == 'add':
                allowed = {'action', 'project', 'scope', 'title', 'goal', 'access', 'auto_wake', 'cwd', 'agent'}
                if set(body) - allowed:
                    raise outcomes.OutcomeError('Unsupported field in outcome request.', 400)
                record = store.add(body, now(), actor=actor)
                watch_map = {row['id']: row for row in watch_store.list()}
                return handler.respond(200, _enrich(record, watch_map, live, current_tmux))
            if action == 'edit':
                oid = body.get('id')
                allowed = {'action', 'id', 'title', 'goal', 'access', 'auto_wake', 'cwd', 'agent'}
                if set(body) - allowed:
                    raise outcomes.OutcomeError('Unsupported field in outcome edit.', 400)
                record = store.edit(oid, body, now(), actor=actor)
                watch_map = {row['id']: row for row in watch_store.list()}
                return handler.respond(200, _enrich(record, watch_map, live, current_tmux))
            if action == 'remove':
                oid = body.get('id')
                with lock:
                    removed = store.remove(oid, actor=actor)
                    watch_removed = _release_watch(watch_store, removed.get('watch_id'), oid,
                                                   keep_watch=bool(body.get('keep_watch')), actor=actor)
                return handler.respond(200, {'id': oid, 'removed': True, 'watch_removed': watch_removed})
            if action == 'watch':
                oid = body.get('id')
                op = body.get('op')
                if op not in ('on', 'off'):
                    raise outcomes.OutcomeError('Choose on or off for the watch.')
                record = store.get(oid)
                if record is None:
                    raise outcomes.OutcomeError('Outcome not found.', 404)
                wid = record.get('watch_id')
                if not wid:
                    raise outcomes.OutcomeError('This outcome has no watch yet.')
                watch_store.act({'id': wid}, op, None, actor=actor)
                watch_map = {row['id']: row for row in watch_store.list()}
                return handler.respond(200, _enrich(record, watch_map, live, current_tmux))
            if action == 'start-tab':
                oid = body.get('id')
                expected_place = None
                if body.get('session') is not None:
                    req_session = body.get('session')
                    req_group = body.get('group') or ''
                    if not isinstance(req_session, str) or not isinstance(req_group, str):
                        raise outcomes.OutcomeError('Choose a valid session and stack.')
                    expected_place = (req_session, req_group)
                with lock:
                    record = store.get(oid)
                    if record is None:
                        raise outcomes.OutcomeError('Outcome not found.', 404)
                    place = find_place(record['project'], run=run)
                    if place is None:
                        raise outcomes.OutcomeError('No live tmux session holds this outcome.', 404)
                    if expected_place is not None and place != expected_place:
                        raise outcomes.OutcomeError('That project or stack moved. Reload and try again.', 409)
                    watch = _watch_by_id(watch_store, record.get('watch_id'))
                    tmux_before = tmux_id()
                    live_entries = entries()
                    tmux_after = tmux_id()
                    if not tmux_before or tmux_before != tmux_after:
                        raise outcomes.OutcomeError('Tether could not verify the tmux server. Try again.', 503)
                    tmux_now = tmux_after
                    live_now = _live_panes(live_entries, tmux_now, tmux_now)
                    owner_entry = _live_watch_owner(watch, live_now, tmux_now)
                    if owner_entry is not None:
                        owner_name = (owner_entry.get('pane_name') or owner_entry.get('agent_name')
                                      or owner_entry.get('label') or '')
                        owner_agent = (owner_entry.get('agent') if owner_entry.get('agent') in AGENTS
                                       else (watch.get('agent') or owner_entry.get('agent') or ''))
                        return handler.respond(200, {
                            'id': oid, 'pane': owner_entry['id'], 'name': owner_name,
                            'agent': owner_agent, 'reused': True,
                        })
                    new_pane, name, agent = _start_tab_for_outcome(
                        record, expected_place=expected_place, entries_fn=lambda: live_entries,
                        folder_of=cwd, run=run, lock=None, watch=watch, adopted=bool(watch),
                        by_user=True, detached=False, agent_override=body.get('agent') or None, changed=None)
                    if watch and tmux_now and tmux_id() == tmux_now:
                        try:
                            watch_store.act({'id': watch['id']}, 'adopt',
                                            {'pane': new_pane, 'tmux': tmux_now, 'agent': agent, 'thread': None},
                                            actor=actor)
                        except watches.Refused:
                            pass
                    store.mark_spawned(oid, now())
                if changed is not None:
                    changed()
                undo.record_tab_start(new_pane, run)
                audit.record('outcome.start', f"Started outcome tab {name} for {oid}", actor=actor,
                             outcome_id=oid, pane=new_pane)
                return handler.respond(201, {'id': oid, 'pane': new_pane, 'name': name, 'agent': agent})
            raise outcomes.OutcomeError('Unknown outcome action.')

        # Agent CLI request (loopback + verified caller pane).
        if not tmux or tmux != current_tmux:
            raise outcomes.OutcomeError('Tether could not verify the tmux server. Try again.', 503)
        entry = next((row for row in all_entries if row['id'] == pane), None)
        owner = watches._owner(entry, tmux)

        if action == 'list':
            if type(body.get('all', False)) is not bool:
                raise outcomes.OutcomeError('Use true or false for all outcomes.')
            watch_map = {row['id']: row for row in watch_store.list()}
            if body.get('all'):
                items = store.list()
            else:
                scope = body.get('scope')
                if scope in ('project', 'stack'):
                    pid, _ = _caller_context(entry, scope, run)
                    items = store.list(project=pid)
                else:
                    pids = set(_caller_project_ids(entry, run))
                    items = [row for row in store.list() if row.get('project') in pids]
            return handler.respond(200, {'outcomes': [_enrich(item, watch_map, live, current_tmux) for item in items]})

        if action == 'show':
            oid = body.get('id')
            record = store.get(oid)
            if record is None:
                raise outcomes.OutcomeError('Outcome not found.', 404)
            watch_map = {row['id']: row for row in watch_store.list()}
            enriched = _enrich(record, watch_map, live, current_tmux)
            wid = record.get('watch_id')
            if wid and wid in watch_map:
                n = body.get('n', 20)
                if type(n) is not int or n < 1:
                    raise outcomes.OutcomeError('Use a positive line count.')
                try:
                    enriched['logs'] = watch_store.act({'id': wid, 'n': n}, 'logs', None)
                except watches.Refused:
                    pass
            return handler.respond(200, enriched)

        if action == 'add':
            scope = body.get('scope', 'project')
            if scope not in outcomes.SCOPES:
                raise outcomes.OutcomeError('Choose project or stack for the scope.')
            pid, resolved_scope = _caller_context(entry, scope, run)
            create_body = dict(body, project=pid, scope=resolved_scope)
            if not create_body.get('cwd'):
                folder = cwd(entry)
                if folder and os.path.isdir(folder):
                    create_body['cwd'] = folder
            if not create_body.get('agent'):
                create_body['agent'] = entry['agent']
            watch_cmd = body.get('watch_cmd')
            existing_watch_id = body.get('watch_id')
            if watch_cmd and existing_watch_id:
                raise outcomes.OutcomeError('Give either --watch-cmd or --watch, not both.')
            with lock:
                if existing_watch_id:
                    existing = _watch_by_id(watch_store, existing_watch_id)
                    if existing is None:
                        raise outcomes.OutcomeError('Watch not found.', 404)
                    if not watches._owned(existing, owner):
                        raise outcomes.OutcomeError('This watch belongs to another tab. Adopt it first.', 403)
                    if existing.get('outcome_id') is not None:
                        raise outcomes.OutcomeError(
                            f"Watch {existing_watch_id} is already linked to outcome {existing['outcome_id']}.", 409)
                watch_body = None
                if watch_cmd:
                    watch_name = body.get('watch_name') or outcomes._valid_single_line(
                        body.get('title'), limit=outcomes.TITLE_LIMIT, label='the outcome title')[:60]
                    watch_body = {'name': watch_name, 'cmd': watch_cmd}
                    if 'cwd' in body:
                        watch_body['cwd'] = body['cwd']
                    if 'min_gap' in body:
                        watch_body['min_gap'] = body['min_gap']
                    watches._check_add(watch_body, create_body.get('cwd') or cwd(entry))
                created_oids = []
                created_wids = []
                create_body.pop('watch_id', None)
                record = None
                try:
                    record = store.add(create_body, now(), actor=actor, created=created_oids)
                    if watch_cmd:
                        watch = watch_store.add(watch_body, owner, create_body.get('cwd') or cwd(entry),
                                                now(), actor=actor, outcome_id=None, enabled=False,
                                                created=created_wids)
                        record = store.set_watch(record['id'], watch['id'], now(), actor=actor)
                        watch_store.link_outcome(watch['id'], record['id'], owner=owner, enable=True, actor=actor)
                    elif existing_watch_id:
                        record = store.set_watch(record['id'], existing_watch_id, now(), actor=actor)
                        watch_store.link_outcome(existing_watch_id, record['id'], owner=owner, actor=actor)
                except Exception:
                    target_oid = record['id'] if record else (created_oids[0] if created_oids else None)
                    created_wid = created_wids[0] if created_wids else None
                    if target_oid:
                        if existing_watch_id:
                            try:
                                watch_store.set_outcome(existing_watch_id, None, expected_outcome=target_oid)
                            except Exception:
                                LOG.exception('Could not roll back watch %s link after failed outcome add', existing_watch_id)
                        if created_wid and _watch_by_id(watch_store, created_wid) is not None:
                            try:
                                _release_watch(watch_store, created_wid, target_oid, keep_watch=False, actor=actor)
                            except Exception:
                                LOG.exception('Could not roll back watch %s after failed outcome add', created_wid)
                        still_linked = (
                            (existing_watch_id
                             and (_watch_by_id(watch_store, existing_watch_id) or {}).get('outcome_id') == target_oid)
                            or (created_wid
                                and (_watch_by_id(watch_store, created_wid) or {}).get('outcome_id') == target_oid)
                        )
                        if not still_linked and store.get(target_oid) is not None:
                            try:
                                store.remove(target_oid)
                            except Exception:
                                LOG.exception('Could not roll back outcome %s after failed add', target_oid)
                    elif created_wid and _watch_by_id(watch_store, created_wid) is not None:
                        try:
                            watch_store.act({'id': created_wid}, 'remove', None, actor=actor)
                        except Exception:
                            LOG.exception('Could not roll back watch %s after failed outcome add', created_wid)
                    raise
            watch_map = {row['id']: row for row in watch_store.list()}
            return handler.respond(200, _enrich(record, watch_map, live, current_tmux))

        if action == 'edit':
            oid = body.get('id')
            record = store.edit(oid, body, now(), actor=actor)
            watch_map = {row['id']: row for row in watch_store.list()}
            return handler.respond(200, _enrich(record, watch_map, live, current_tmux))

        if action == 'attach':
            oid = body.get('id')
            watch_cmd = body.get('watch_cmd')
            target_watch_id = body.get('watch_id')
            if watch_cmd and target_watch_id:
                raise outcomes.OutcomeError('Give either --watch-cmd or --watch, not both.')
            with lock:
                record = store.get(oid)
                if record is None:
                    raise outcomes.OutcomeError('Outcome not found.', 404)
                old_watch_id = record.get('watch_id')
                prev_record = dict(record)
                if watch_cmd:
                    watch_name = body.get('watch_name') or record['title'][:60]
                    watch_body = {'name': watch_name, 'cmd': watch_cmd}
                    if 'cwd' in body:
                        watch_body['cwd'] = body['cwd']
                    if 'min_gap' in body:
                        watch_body['min_gap'] = body['min_gap']
                    watches._check_add(watch_body, cwd(entry))
                    created_wids = []
                    new_watch_id = None
                    try:
                        watch = watch_store.add(watch_body, owner, cwd(entry), now(), actor=actor,
                                                outcome_id=None, enabled=False, created=created_wids)
                        new_watch_id = watch['id']
                        record = store.set_watch(oid, new_watch_id, now(), actor=actor,
                                                 cwd=body.get('cwd') or cwd(entry), agent=entry['agent'])
                        watch_store.link_outcome(new_watch_id, oid, owner=owner,
                                                 remove_old_id=old_watch_id, enable=True, actor=actor)
                    except Exception:
                        _reconcile_attach_failure(
                            store, watch_store, prev_record, new_watch_id=new_watch_id,
                            created_wid=created_wids[0] if created_wids else None,
                            owner=owner, remove_old=True, adopt=False, enable=True,
                            restore_cwd=True, actor=actor)
                        raise
                elif target_watch_id:
                    existing = _watch_by_id(watch_store, target_watch_id)
                    if existing is None:
                        raise outcomes.OutcomeError('Watch not found.', 404)
                    if existing.get('outcome_id') not in (None, oid):
                        raise outcomes.OutcomeError(
                            f"Watch {target_watch_id} is already linked to outcome {existing['outcome_id']}.", 409)
                    try:
                        record = store.set_watch(oid, target_watch_id, now(), actor=actor, agent=entry['agent'])
                        watch_store.link_outcome(target_watch_id, oid, owner=owner, adopt=True, actor=actor)
                    except Exception:
                        _reconcile_attach_failure(
                            store, watch_store, prev_record, new_watch_id=target_watch_id,
                            created_wid=None, owner=owner, remove_old=False, adopt=True,
                            enable=False, restore_cwd=False, actor=actor)
                        raise
                else:
                    if not old_watch_id:
                        raise outcomes.OutcomeError('This outcome has no watch yet. Pass --watch-cmd or --watch.')
                    existing = _watch_by_id(watch_store, old_watch_id)
                    if existing is None:
                        raise outcomes.OutcomeError('Linked watch no longer exists. Pass --watch-cmd to create a new one.', 404)
                    if existing.get('outcome_id') not in (None, oid):
                        raise outcomes.OutcomeError(
                            f"Watch {old_watch_id} is linked to outcome {existing['outcome_id']}.", 409)
                    try:
                        record = store.set_watch(oid, old_watch_id, now(), actor=actor, agent=entry['agent'])
                        watch_store.link_outcome(old_watch_id, oid, owner=owner, adopt=True, actor=actor)
                    except Exception:
                        _reconcile_attach_failure(
                            store, watch_store, prev_record, new_watch_id=old_watch_id,
                            created_wid=None, owner=owner, remove_old=False, adopt=True,
                            enable=False, restore_cwd=False, actor=actor)
                        raise
            watch_map = {row['id']: row for row in watch_store.list()}
            return handler.respond(200, _enrich(record, watch_map, live, current_tmux))

        if action == 'report':
            oid = body.get('id')
            record = store.report(oid, body.get('status'), body.get('summary', ''), now(), actor=actor)
            watch_map = {row['id']: row for row in watch_store.list()}
            return handler.respond(200, _enrich(record, watch_map, live, current_tmux))

        if action == 'remove':
            oid = body.get('id')
            with lock:
                removed = store.remove(oid, actor=actor)
                watch_removed = _release_watch(watch_store, removed.get('watch_id'), oid,
                                               keep_watch=bool(body.get('keep_watch')), actor=actor)
            return handler.respond(200, {'id': oid, 'removed': True, 'watch_removed': watch_removed})

        raise outcomes.OutcomeError('Unknown outcome action.')
    except (outcomes.OutcomeError, watches.Refused, projects.ProjectError, groups.GroupError) as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except (OSError, subprocess.SubprocessError):
        LOG.exception('Could not update outcomes')
        handler.respond(500, {'error': 'Could not update Tether outcomes.'})


def on_watch_event(store):
    """Callback for watches.Runner: mark the linked outcome broken when new or recovered events arrive."""
    def handle(watch, lines, now, reconcile=False, event_at=None):
        oid = watch.get('outcome_id')
        if oid and lines:
            when = event_at if event_at is not None else (watch.get('last_event_at') or now)
            store.mark_broken(oid, lines[-1], now=now, event_at=when, reconcile=reconcile,
                              watch_id=watch.get('id'))
    return handle


def on_parked_wake(*, store, entries, folder_of, tmux_id, run=subprocess.run, clock=time.time, changed=None):
    """Callback for watches.Runner: auto-spawn an outcome tab detached when its watch is parked and breaks.

    Caller (watches.Runner._wake_parked) already holds SEND_LOCK, so launch runs with lock=None.
    """
    def handle(watch, directory, _lock):
        oid = watch.get('outcome_id')
        if not oid:
            return None
        outcome = store.get(oid)
        if not outcome or not outcome.get('auto_wake'):
            return None
        now = clock()
        cooldown = max(watch.get('min_gap', 60), outcomes.SPAWN_COOLDOWN_MIN)
        last_spawn = outcome.get('last_spawn_at')
        if last_spawn is not None and now - last_spawn < cooldown:
            return None
        current_tmux = tmux_id()
        if not current_tmux:
            return None
        if find_place(outcome['project'], run=run) is None:
            return None
        if watch.get('crash_alert'):
            events_text = f"Watch {watch['id']} stopped after 5 crashes. Last error: {watch.get('last_error', '')}"
        else:
            count, files, loss = watches._event_files(watch, directory)
            events_text = f"{count} new event(s) from watch {watch['id']}: {files}.{loss}"
        pane, name, agent = _start_tab_for_outcome(
            outcome, expected_place=None, entries_fn=entries,
            folder_of=folder_of, run=run, lock=None, watch=watch, adopted=True,
            events_text=events_text, by_user=False, detached=True, changed=changed)
        store.mark_spawned(oid, now)
        audit.record('outcome.wake', f"Woke new outcome tab {name} for {oid}",
                     outcome_id=oid, watch_id=watch['id'], pane=pane)
        return {'pane': pane, 'tmux': current_tmux, 'agent': agent, 'thread': None}
    return handle
