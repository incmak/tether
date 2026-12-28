"""Sweep Done tasks using continuous idle, activity and view observations."""
import subprocess
import sys
import threading
import time

import backlog_release
import groups
import helper_close
import helper_tabs
import injected_prompts
import task_tree
import task_tree_api


class Closer:
    def __init__(self, now=time.monotonic):
        self.now = now
        self.timers = {}
        self.generation = 0
        self._reset_lock = threading.Lock()

    def reset(self):
        with self._reset_lock:
            self.generation += 1

    def _signature(self, pane, tree, backlog, user_prompt_at, activity, viewed):
        members = [pane, *sorted(tree.children(pane))]
        if pane in task_tree.pending_roots(tree.options, tree.entries, tree.fields):
            return None
        root = tree.entries[pane]
        root_row = tree.status_row(pane)
        child_rows = [tree.status_row(child) for child in members[1:]]
        if not task_tree.is_done(root, root_row, child_rows,
                                 tree.options.get(pane), backlog, user_prompt_at):
            return None
        if any(helper_close.has_background_work(row, tree.entries[member])
               for member, row in zip(members, (root_row, *child_rows))):
            return None
        signature = []
        for member in members:
            entry, options = tree.entries[member], tree.options.get(member)
            thread = helper_tabs.verified_thread(entry)
            version = activity(entry)
            try:
                prompt_at = user_prompt_at(entry)
            except injected_prompts.ProvenanceUnknown as exc:
                # is_done already refused an unknown prompt after the root's Done mark. Elsewhere it only marks change.
                prompt_at = ('unknown', exc.at, exc.user_at)
            except injected_prompts.ReceiptsUnreadable:
                return None
            viewing, last_view = viewed(member)
            if (viewing or not thread or options is None or options.session != entry.get('tmux_session')
                    or entry.get('agent') not in ('claude', 'codex') or version is None):
                return None
            signature.append((member, thread, options, version, prompt_at, last_view))
        return tuple(signature)

    def observe(self, tree, fresh, *, enabled, lock, activity, viewed, draft, changed, user_prompt_at):
        now = self.now()
        previous, self.timers = self.timers, {}
        if not enabled():
            return []
        backlog = task_tree.done_items()
        candidates = [pane for pane in tree.options
                      if pane in tree.entries and pane not in tree.fields
                      and not task_tree.placement(pane, tree.options, tree.entries)]
        generation = self.generation
        closed = []
        for pane in candidates:
            signature = self._signature(pane, tree, backlog, user_prompt_at, activity, viewed)
            if signature is None:
                continue
            key = (generation, signature)
            since, last = previous.get(pane, (now, None))
            if key != last:
                since = now
            self.timers[pane] = since, key
            if now - since < task_tree.CLOSE_AFTER or not lock.acquire(timeout=2):
                continue
            try:
                with groups.LOCK(), helper_tabs.record_lock(), backlog_release.budget():
                    live = fresh()
                    if pane not in live.entries or pane in live.fields:
                        continue

                    def validate(current, killed):
                        remaining = tuple(row for row in signature if row[0] not in killed)
                        if any(draft(current.entries[member]) for member, *_ in remaining if member in current.entries):
                            raise helper_tabs.Stale('A task or helper has an unsent draft.')
                        if (self.generation != generation or not enabled()
                                or pane not in current.entries or pane in current.fields
                                or self._signature(pane, current, task_tree.done_items(), user_prompt_at, activity, viewed)
                                != remaining):
                            raise helper_tabs.Stale('Done status, activity, viewing, or task membership changed.')

                    def recheck(killed):
                        validate(fresh(), killed)

                    validate(live, ())
                    plan, captures, server = task_tree_api.prepare_close(pane, live)
                    idle = {child['pane'] for child in plan['idle']}
                    if plan['working'] or plan['task']['state'] != 'idle' or len(captures) != len(idle) + 1:
                        continue
                    result = task_tree_api.close_task(pane, live, idle, plan, captures, server, recheck=recheck)
                    closed.extend(result['closed'])
            except task_tree_api.CloseInterrupted as exc:
                closed.extend(member for member, _ in exc.members)
                print(f'task auto-close {pane}: {exc}', file=sys.stderr)
            except helper_tabs.Stale as exc:
                print(f'task auto-close {pane}: {exc}', file=sys.stderr)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                print(f'task auto-close {pane}: {exc}', file=sys.stderr)
            finally:
                self.timers.pop(pane, None)
                changed()
                lock.release()
        return closed


def clear_obsolete_marks(tree, lock, user_prompt_at):
    """Forget proven obsolete marks and return the panes whose prompt reads failed."""
    unreadable = set()
    for pane, options in tree.options.items():
        if not (options.done or options.reopened):
            continue
        entry = tree.entries.get(pane)
        thread = helper_tabs.verified_thread(entry)
        if not thread:
            continue
        values = {}
        try:
            if options.done and not task_tree.manual_mark(entry, options, user_prompt_at):
                values.update(done=None, done_at=None)
        except injected_prompts.ReceiptsUnreadable:
            unreadable.add(pane)
            continue
        if options.reopened and options.reopened != thread:
            values['reopened'] = None
        if values and lock.acquire(timeout=2):
            try:
                current = helper_tabs.read_panes(tree.run).get(pane)
                if current == options:
                    task_tree.set_marks(pane, tree.run, **values)
            finally:
                lock.release()
    return unreadable
