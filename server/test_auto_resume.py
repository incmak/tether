"""Auto-resume uses an isolated cache and fake tmux, never real terminals."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import importlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import agents
import auto_resume
import paths
import server

THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'
GROUPS = '[{"id": "g1a2b3c4d", "name": "Docs", "project": ""}]'


class FakeTmux:
    def __init__(self):
        self.calls = []
        self.server = '10:100'
        self.panes = {}
        self.next_id = 10
        self.before = lambda argv: None
        self.screen = 'resume error'
        self.globals = {}  # global options and server formats, such as @continuum-restore and start_time
        self.wrapped = []  # the if-shell commands that bind other commands to one server
        self.session_options = {}  # session id: options that set-option -t wrote

    def add(self, entry, **options):
        self.panes[entry['id']] = dict(pane_id=entry['id'], session_id=entry['tmux_session'],
                                      session_name=entry['label'].split(':')[0], window_id='@' + entry['id'][1:],
                                      pane_current_path=entry['cwd'], window_index=entry['position'].split('.')[0],
                                      pane_index=entry['position'].split('.')[1], **options)

    def lose(self, identifier=None):
        self.server = identifier
        self.panes.clear()
        self.session_options.clear()

    def __call__(self, argv, **kwargs):
        if argv[1] == 'if-shell':
            result = self.guarded(argv)
        else:
            self.calls.append(argv)
            self.before(argv)
            result = self.execute(argv)
        if result.returncode and kwargs.get('check'):
            raise subprocess.CalledProcessError(result.returncode, argv, result.stdout, result.stderr)
        return result

    @staticmethod
    def parse(text):
        """The commands in a tmux command string, for the forms auto_resume._quote writes: '...' quotes, \\n and \\'
        outside them, a bare ; between commands. A raw newline would mean the tmux parser changes the text."""
        assert '\n' not in text, 'a raw newline reaches the tmux parser: ' + repr(text)
        commands, args, word, quoted, index = [], [], '', False, 0
        while index < len(text):
            char = text[index]
            if char == "'":
                end = text.index("'", index + 1)
                word, quoted, index = word + text[index + 1:end], True, end + 1
            elif char == '\\':
                word, quoted, index = word + ('\n' if text[index + 1] == 'n' else text[index + 1]), True, index + 2
            elif char == ' ':
                if quoted or word:
                    args.append(word)
                word, quoted, index = '', False, index + 1
            elif char == ';' and not word and not quoted:
                commands.append(args)
                args, index = [], index + 1
            else:
                word, index = word + char, index + 1
        if quoted or word:
            args.append(word)
        return [command for command in [*commands, args] if command]

    def guarded(self, argv):
        """if-shell -F '#{==:#{pid}:#{start_time},ID}' 'COMMANDS' 'ELSE': tmux checks the server and runs COMMANDS in
        one step. before sees each inner command first, so a test can replace the server just before it arrives."""
        self.wrapped.append(argv)
        condition = argv.index('-F') + 1
        commands = [[argv[0], *command] for command in self.parse(argv[condition + 1])]
        otherwise = [[argv[0], *command] for command in self.parse(argv[condition + 2])] if len(argv) > condition + 2 else []
        for command in commands:
            self.before(command)
        if not self.server:
            return subprocess.CompletedProcess(argv, 1, '', 'no server running on /srv/tmux/default')
        match = re.fullmatch(r'#\{==:#\{pid\}:#\{start_time\},(\d+:\d+)\}', argv[condition])
        if not match or match[1] != self.server:
            commands = otherwise
        output = ''
        for command in commands:
            self.calls.append(command)
            result = self.execute(command)
            if result.returncode:
                return subprocess.CompletedProcess(argv, result.returncode, output, result.stderr)
            output += result.stdout + '\n' if result.stdout else ''
        return subprocess.CompletedProcess(argv, 0, output, '')

    def execute(self, argv):
        command = argv[1]
        output = ''
        code = 0
        error = ''
        if command == 'display-message':
            if not self.server:
                code, error = 1, 'no server running on /srv/tmux/default'
            elif argv[-1] == '#{pid}:#{start_time}':
                output = self.server
            elif argv[-1] == '#{window-size}\t#{window_width}\t#{window_height}':
                output = 'latest\t120\t40'
            elif '-t' not in argv:
                output = re.sub(r'#\{([^}]+)\}', lambda match: self.globals.get(match[1], ''), argv[-1])
            else:
                target = argv[argv.index('-t') + 1]
                row = (next((row for row in self.panes.values() if row['session_id'] == target[:-1]), None)
                       if target.endswith(':') else self.panes.get(target))
                if row is None:
                    code, error = 1, 'no target'
                else:
                    output = re.sub(r'#\{([^}]+)\}', lambda match: row.get(match[1], ''), argv[-1])
        elif command == 'list-panes':
            rows = list(self.panes.values())
            if '-s' in argv:
                target = argv[argv.index('-t') + 1].lstrip('=').rstrip(':')
                rows = [row for row in rows if target in (row['session_name'], row['session_id'])]
            fmt = argv[argv.index('-F') + 1]
            output = '\n'.join(re.sub(r'#\{([^}]+)\}', lambda match: row.get(match[1], ''), fmt) for row in rows)
            if not rows:
                code, error = 1, 'no panes'
        elif command in ('new-session', 'new-window'):
            self.next_id += 1
            pane = '%' + str(self.next_id)
            folder = argv[argv.index('-c') + 1]
            if command == 'new-session':
                session_id, name = '$' + str(self.next_id), argv[argv.index('-s') + 1]
                self.server = self.server or '20:200'
                position = '0.0'
            else:
                window = argv[argv.index('-t') + 1]
                row = next(row for row in self.panes.values() if row['window_id'] == window)
                session_id, name = row['session_id'], row['session_name']
                position = str(int(row['window_index']) + 1) + '.0'
            self.add(dict(id=pane, tmux_session=session_id, label=name, cwd=folder, position=position))
            pid, start = self.server.split(':')
            values = dict(self.panes[pane], pid=pid, start_time=start)
            output = re.sub(r'#\{([^}]+)\}', lambda match: values.get(match[1], ''), argv[argv.index('-F') + 1])
        elif command == 'set-option' and '-p' in argv:
            self.panes[argv[argv.index('-t') + 1]][argv[-2]] = argv[-1]
        elif command == 'set-option' and '-t' in argv and '-w' not in argv:
            self.session_options.setdefault(argv[argv.index('-t') + 1], {})[argv[-2]] = argv[-1]
        elif command == 'show-options' and '-g' in argv[2]:
            output = self.globals.get(argv[-1], '')
        elif command == 'send-keys':
            target = argv[argv.index('-t') + 1]
            if target not in self.panes:
                code, error = 1, "can't find pane: " + target
            else:
                self.panes[target].setdefault('keys', []).append(argv[-1])
        elif command == 'capture-pane':
            output = self.screen
        elif command == 'kill-pane':
            self.panes.pop(argv[-1], None)
        elif command == 'list-sessions':
            output = '\n'.join(sorted({row['session_id'] for row in self.panes.values()}))
        elif command == 'kill-session':
            self.panes = {pane: row for pane, row in self.panes.items() if row['session_id'] != argv[-1]}
        return subprocess.CompletedProcess(argv, code, output, error)


class AutoResumeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cache = Path(temporary.name)
        self.enterContext(patch.object(paths, 'CACHE', self.cache))
        self.enterContext(patch.object(auto_resume, '_tombstones', {}))
        self.enterContext(patch.object(auto_resume, '_cache', (None, {})))
        self.enterContext(patch.object(paths, 'SCOPE_TMUX', False))
        self.prefs = {}
        self.enterContext(patch.object(auto_resume.prefs_sync, 'load', side_effect=lambda: {'prefs': self.prefs}))
        self.find_chat = self.enterContext(patch.object(auto_resume.history, 'find_chat', return_value={'cwd': '/Users/test'}))
        self.isdir = self.enterContext(patch.object(auto_resume.os.path, 'isdir', return_value=True))
        self.tmux = FakeTmux()
        self.entry = dict(id='%1', agent='claude', thread=THREAD, writable=True,
                          tmux_session='$1', label='work', position='0.0', cwd='/Users/test',
                          transcript='/Users/test/chat.jsonl', pane_name='Task', pane_icon='')
        self.entries = [self.entry]
        self.clock = 1000
        self.tmux.add(self.entry)
        self.states = {}
        self.sleeps = []
        self.changed = Mock()

    def tick(self, entries=None, status_of=None):
        auto_resume.tick(entries=entries or (lambda: self.entries), folder_of=lambda e: e['cwd'],
                         status_of=status_of or (lambda e: {'state': self.states.get(e['id'], 'Idle')}),
                         display_dir=lambda e: e['cwd'],
                         run=self.tmux, now=lambda: self.clock, sleep=self.sleeps.append, on_change=self.changed)

    def saved(self):
        return json.loads((self.cache / 'open-tabs.json').read_text())

    def test_canary_is_not_saved_for_restore(self):
        self.entries.append(dict(self.entry, canary=True, id='%2', thread='0f8fad5b-d9cb-469f-a165-70867728950f'))
        self.tick()
        self.assertEqual(set(self.saved()['tabs']), {THREAD})

    def test_tick_saves_live_tab_when_another_panes_pid_disappears_in_discovery(self):
        self.tmux.panes.clear()
        gone = dict(self.entry, id='%2', position='1.0')
        self.tmux.add(gone, pane_pid='200', pane_dead='0')
        self.tmux.add(self.entry, pane_pid='100', pane_dead='0')
        processes = {200: (1, 'zsh'), 100: (1, 'claude')}
        registry = dict(pid=100, tmux='fake.%1', cwd=self.entry['cwd'], sessionId=THREAD, registry='/fake/100.json')
        with patch.object(agents, 'HOME', self.cache), \
                patch.object(agents.pane_view, 'zoom_repair_all'), \
                patch.object(agents.procinfo, 'table', return_value=processes), \
                patch.object(agents, 'claude_registries', return_value=[registry]), \
                patch.object(agents, 'codex_database'), \
                patch.object(agents, 'process_start', side_effect=[FileNotFoundError('/proc/200/stat'), '100', '100']):
            self.tick(entries=lambda: agents.discover({}, self.tmux))
        self.assertEqual({thread: tab['pane'] for thread, tab in self.saved()['tabs'].items()}, {THREAD: '%1'})

    def test_tick_saves_other_tabs_when_a_pid_disappears_during_status(self):
        live = self.add(2)
        status = Mock(side_effect=[ProcessLookupError(100), {'state': 'Working'}])
        self.tick(status_of=status)
        tabs = self.saved()['tabs']
        self.assertEqual(list(tabs), [live['thread']])
        self.assertTrue(tabs[live['thread']]['working'])

    def test_closed_tab_stays_gone_after_loss_and_stale_discovery(self):
        self.tick()
        self.assertIn(THREAD, self.saved()['tabs'])
        auto_resume.forget_pane('%1', run=self.tmux, now=lambda: self.clock)
        self.assertEqual(self.saved()['tabs'], {})
        self.tick()  # A stale discovery result must not undo the close.
        self.assertEqual(self.saved()['tabs'], {})
        self.tmux.server = None
        self.entries = []
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})
        self.assertFalse(any('send-keys' in call for call in self.tmux.calls))

    def add(self, number, **fields):
        entry = dict(self.entry, id='%' + str(number), thread=f'{number:08x}-d9cb-469f-a165-70867728950e', **fields)
        self.entries.append(entry)
        self.tmux.add(entry)
        return entry

    def sends(self):
        return [call for call in self.tmux.calls if call[1] == 'send-keys']

    def resumes(self):
        """The resume commands typed: one send-keys list types the command, then Enter."""
        return [call for call in self.sends() if '-l' in call]

    def restart(self, identifier=None):
        self.tmux.lose(identifier)
        self.entries = []
        self.tick()

    def store(self, saved):
        (self.cache / 'open-tabs.json').write_text(json.dumps(saved))

    def test_forget_session_removes_all_its_tabs_and_tombstones_stale_rows(self):
        other = self.add(2, label='work:1.0', position='1.0')
        kept = self.add(3, label='other', tmux_session='$2')
        self.tick()
        auto_resume.forget_session('$1', run=self.tmux, now=lambda: self.clock)
        self.tick()
        self.assertEqual(set(self.saved()['tabs']), {kept['thread']})
        self.assertNotIn(other['thread'], self.saved()['tabs'])
        self.assertIn(('10:100', '%2'), auto_resume._tombstones)

    def test_failed_kill_can_reappear_after_tombstone_ttl(self):
        self.tick()
        auto_resume.forget_pane('%1', run=self.tmux, now=lambda: self.clock)
        self.clock += 29
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})
        self.clock += 1
        self.tick()
        self.assertIn(THREAD, self.saved()['tabs'])

    def test_forget_new_session_id_removes_waiting_tabs_with_old_or_empty_ids(self):
        self.tick()
        saved = self.saved()
        for old_id in ('$old', ''):
            with self.subTest(session_id=old_id):
                saved['tabs'][THREAD].update(state='pending', pane='', session_id=old_id)
                self.store(saved)
                self.tmux.lose('30:300')
                live = dict(self.entry, id='%99', tmux_session='$99', thread=None)
                self.tmux.add(live)
                self.entries = [live]
                def before(argv):
                    if '-t' in argv:  # the session lookups run after the first tombstone; the server lookup before it
                        self.assertIn(('30:300', '$99'), auto_resume._tombstones)
                self.tmux.before = before
                auto_resume.forget_session('$99', run=self.tmux, now=lambda: self.clock)
                self.tmux.before = lambda argv: None
                self.assertEqual(self.saved()['tabs'], {})
                self.tick()
                self.assertEqual(self.sends(), [])

    def test_forget_session_removes_waiting_siblings_before_lookup_failure(self):
        waiting = self.add(2)
        self.tick()
        saved = self.saved()
        saved['tabs'][waiting['thread']].update(state='pending', pane='', session_id='')
        self.store(saved)
        auto_resume.forget_session('$1', run=Mock(side_effect=subprocess.TimeoutExpired('tmux', 5)))
        self.assertEqual(self.saved()['tabs'], {})

    def test_failed_session_name_lookup_does_not_remove_waiting_tabs(self):
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD].update(state='pending', pane='', session_id='')
        self.store(saved)
        run = Mock(return_value=subprocess.CompletedProcess([], 1, 'work', 'no session'))
        auto_resume.forget_session('$99', run=run, now=lambda: self.clock)
        self.assertIn(THREAD, self.saved()['tabs'])

    def test_empty_session_name_lookup_keeps_waiting_tab_with_empty_name(self):
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD].update(state='pending', pane='', session_id='', session='')
        self.store(saved)
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        auto_resume.forget_session('$99', run=run, now=lambda: self.clock)
        self.assertIn(THREAD, self.saved()['tabs'])

    def test_close_of_reused_session_id_keeps_waiting_tabs_of_another_session(self):
        self.tick()
        with patch.object(auto_resume, 'launch', return_value=False):
            self.restart()
        self.assertEqual(self.saved()['tabs'][THREAD]['session_id'], '')
        self.tmux.server = '30:300'
        other = dict(self.entry, id='%99', label='other', tmux_session='$1', thread=None)
        self.tmux.add(other)
        self.entries = [other]
        auto_resume.forget_session('$1', run=self.tmux, now=lambda: self.clock)
        self.assertIn(THREAD, self.saved()['tabs'])
        self.tick()
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')

    def test_missing_pane_is_closed_after_grace_and_stays_closed_on_loss(self):
        self.tick()
        self.entries = []
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['missing_since'], self.clock)
        self.clock += auto_resume.CLOSE_AFTER
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})
        self.restart()
        self.assertEqual(self.sends(), [])

    def test_missing_pane_that_returns_within_grace_stays(self):
        self.tick()
        self.entries = []
        self.tick()
        self.clock += auto_resume.CLOSE_AFTER - 1
        self.entries = [self.entry]
        self.tick()
        self.assertIsNone(self.saved()['tabs'][THREAD]['missing_since'])

    def test_missing_pane_already_closed_before_server_loss_is_dropped(self):
        self.tick()
        self.entries = []
        self.tick()
        self.clock += auto_resume.CLOSE_AFTER + 1
        self.restart()
        self.assertEqual(self.saved()['tabs'], {})
        self.assertEqual(self.sends(), [])

    def test_archive_tab_and_session_excludes_until_restored(self):
        for prefs in ({'archivedTabs': {'%1': {'dir': '/Users/test', 'thread': THREAD}}},
                      {'archivedTabs': {'%1': {'dir': '/Users/test', 'thread': None}}},
                      {'archived': {'$1': 'work'}}):
            with self.subTest(prefs=prefs):
                self.tick()
                self.prefs.update(prefs)
                self.tick()
                self.assertEqual(self.saved()['tabs'], {})
                self.prefs.clear()
                self.tick()
                self.assertIn(THREAD, self.saved()['tabs'])
                self.prefs.update(prefs)
                self.tick()
                self.restart()
                self.assertEqual(self.sends(), [])
                self.entries = [self.entry]
                self.tmux.server = '30:300'
                self.tmux.add(self.entry)
                self.prefs.clear()

    def test_archive_match_uses_display_dir_thread_and_session_name(self):
        self.entry.update(label='work:2.0', position='2.0')
        for archived in ({'dir': '~/elsewhere', 'thread': THREAD},
                         {'dir': '/Users/test', 'thread': 'different'}):
            self.prefs['archivedTabs'] = {'%1': archived}
            self.tick()
            self.assertIn(THREAD, self.saved()['tabs'])
        self.prefs = {'archived': {'$1': 'work'}}
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})

    def test_archive_removes_waiting_tabs_only_for_a_matching_live_session(self):
        other = self.add(2, label='other', tmux_session='$2')
        self.tick()
        saved = self.saved()
        for tab in saved['tabs'].values():
            tab.update(state='pending', pane='', session_id='')
        for archived, removed in (({'$99': 'work'}, True), ({'$old': 'work'}, False),
                                  ({'$99': 'other'}, False)):
            with self.subTest(archived=archived):
                self.store(saved)
                self.tmux.lose('30:300')
                self.tmux.calls.clear()
                # An archived session can have only an ineligible shell pane.
                live = dict(self.entry, id='%99', tmux_session='$99', agent='shell', thread=None, writable=False)
                self.tmux.add(live)
                self.entries = [live]
                self.prefs['archived'] = archived
                self.tick()
                tabs = self.saved()['tabs']
                self.assertEqual(THREAD not in tabs, removed)
                self.assertEqual(tabs[other['thread']]['state'], 'resuming')
                self.assertEqual(sum(THREAD in call[-1] for call in self.sends()), 0 if removed else 1)
                self.tick()
                self.assertEqual(sum(THREAD in call[-1] for call in self.sends()), 0 if removed else 1)

    def test_restart_preserves_order_options_profile_and_only_sends_command_enter(self):
        self.entry.update(label='zeta:3.0', position='3.0')
        self.tmux.add(self.entry)
        second = self.add(2, label='zeta:1.2', position='1.2', agent='codex', codex_profile='foundry')
        first = self.add(3, label='alpha', tmux_session='$3', position='4.0')
        self.tmux.panes['%2'].update({'@chat_name': 'Saved', '@chat_icon': 'star', '@chat_icon_by': 'user',
                                     '@chat_name_at': '123', '@project': 'project-1', '@project_rev': 'rev',
                                     '@worktree': 'tree', '@group': 'g1a2b3c4d',
                                     '@groups': GROUPS, '@chat_name_by': 'user'})
        self.tmux.panes['%3']['@chat_name_by'] = 'cleared'  # a name the person cleared: no name, but the mark stays
        self.tick()
        saved_options = self.saved()['tabs'][second['thread']]['options']
        self.assertEqual(saved_options['@chat_name_by'], 'user')
        self.assertEqual(self.saved()['tabs'][first['thread']]['options'], {'@chat_name_by': 'cleared'})
        self.restart()
        commands = [call[-1] for call in self.sends()[::2]]
        self.assertEqual(commands, ['claude --resume ' + first['thread'],
                                    'codex -p foundry resume ' + second['thread'], 'claude --resume ' + THREAD])
        self.assertEqual(len(self.sends()), 6)
        for command, enter in zip(self.sends()[::2], self.sends()[1::2]):
            self.assertEqual(command[1:4], ['send-keys', '-t', enter[3]])
            self.assertEqual(command[4], '-l')
            self.assertEqual(enter[4:], ['Enter'])
        created = [call[1] for call in self.tmux.calls if call[1] in ('new-session', 'new-window')]
        self.assertEqual(created, ['new-session', 'new-session', 'new-window'])
        tab = self.saved()['tabs'][second['thread']]
        for opt, value in saved_options.items():
            self.assertIn([paths.TMUX, 'set-option', '-p', '-t', tab['pane'], opt, value], self.tmux.calls)
        self.assertIn([paths.TMUX, 'set-option', '-t', tab['session_id'], '@project', 'project-1'], self.tmux.calls)
        self.assertEqual(saved_options['@group'], 'g1a2b3c4d')
        cleared = self.saved()['tabs'][first['thread']]
        self.assertIn([paths.TMUX, 'set-option', '-p', '-t', cleared['pane'], '@chat_name_by', 'cleared'], self.tmux.calls)
        self.assertEqual(self.tmux.panes[tab['pane']]['@group'], 'g1a2b3c4d')
        self.assertIn([paths.TMUX, 'set-option', '-t', tab['session_id'], '@groups', GROUPS], self.tmux.calls)
        self.assertEqual(tab['profile'], 'foundry')
        self.assertEqual(self.sleeps, [auto_resume.GAP, auto_resume.GAP])
        self.changed.assert_called_once_with()

    def test_restart_preserves_worktree_branch_and_folder_after_resume(self):
        folder = '/Users/test/worktrees/feature-x'
        self.entry['cwd'] = folder
        self.tmux.add(self.entry, **{'@worktree': 'feature/x'})
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['options']['@worktree'], 'feature/x')
        self.assertEqual(self.saved()['tabs'][THREAD]['folder'], folder)

        self.restart()
        tab = self.saved()['tabs'][THREAD]
        pane = tab['pane']
        self.assertNotEqual(pane, self.entry['id'])
        self.assertEqual(tab['options']['@worktree'], 'feature/x')
        self.assertEqual(tab['folder'], folder)
        self.assertEqual(self.tmux.panes[pane]['pane_current_path'], folder)
        self.assertEqual(self.tmux.panes[pane]['@worktree'], 'feature/x')
        self.assertEqual(self.sends(), [
            [paths.TMUX, 'send-keys', '-t', pane, '-l', 'claude --resume ' + THREAD],
            [paths.TMUX, 'send-keys', '-t', pane, 'Enter'],
        ])

    def test_restart_preserves_done_author_and_accepts_older_saved_marks(self):
        older = self.add(2, position='1.0')
        marks = {'@tether_done': THREAD, '@tether_done_at': '900', '@tether_done_by': 'agent'}
        old_marks = {'@tether_done': older['thread'], '@tether_done_at': '800'}
        self.tmux.panes['%1'].update(marks)
        self.tmux.panes['%2'].update(old_marks)
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['options'], marks)
        self.assertEqual(self.saved()['tabs'][older['thread']]['options'], old_marks)

        self.restart()
        for thread, expected in ((THREAD, marks), (older['thread'], old_marks)):
            with self.subTest(thread=thread):
                pane = self.saved()['tabs'][thread]['pane']
                self.assertEqual({key: value for key, value in self.tmux.panes[pane].items()
                                  if key.startswith('@tether_done')}, expected)

    def test_existing_session_options_are_set_before_keys_and_name_before_rename(self):
        self.tmux.panes['%1']['@project'] = 'project-1'
        self.tmux.panes['%1']['@chat_icon'] = 'star'
        self.tick()
        self.entries = []
        self.tmux.server = '30:300'
        self.tick()
        pane = self.saved()['tabs'][THREAD]['pane']
        calls = self.tmux.calls
        name = calls.index([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_name', 'Task'])
        icon = calls.index([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_icon', 'star'])
        rename = calls.index([paths.TMUX, 'rename-window', '-t', pane, 'Task'])
        send = calls.index(self.sends()[0])
        self.assertLess(name, rename)
        self.assertLess(name, icon)
        self.assertLess(rename, send)
        session_id = self.saved()['tabs'][THREAD]['session_id']
        project = calls.index([paths.TMUX, 'set-option', '-t', session_id, '@project', 'project-1'])
        self.assertLess(project, send)
        self.assertEqual([call[1] for call in calls].count('new-window'), 1)

    def _resume_beside_restored_pane(self, changes=None, **options):
        """Lose the server; a restore then puts a pane in the tab's session before Tether resumes the tab."""
        self.tick()
        self.tmux.lose('30:300')
        self.entries = []
        # A continuum restore started the shell 12 s after the server; it drew its prompt 1 s later.
        self.tmux.globals.update({'@continuum-restore': 'on', 'start_time': '5000'})
        self.clock = 5000 + auto_resume.RESTORE_SECS
        self.shell_start = 5012.0
        self.started = self.enterContext(patch.object(
            auto_resume, '_started', side_effect=lambda pid: 5000.0 if pid == '100' else self.shell_start))
        restore = options.pop('restore', 'on')
        self.tmux.globals['@continuum-restore'] = restore
        self.shell_start = options.pop('shell_start', 5012.0)
        options = {'start_time': '5000', 'window_activity': '5013', 'pane_pid': '4242', 'pid': '100',
                   'pane_in_mode': '0', 'pane_synchronized': '0', 'pane_input_off': '0', **options}
        self.tmux.add(dict(self.entry, id='%7', thread=None, **(changes or {})), **options)
        self.tick()
        return self.saved()['tabs'].get(THREAD)

    def test_restored_idle_shell_at_the_tab_position_is_reused_not_duplicated(self):
        tab = self._resume_beside_restored_pane(pane_current_command='zsh')
        self.assertEqual((tab['pane'], tab['state']), ('%7', 'resuming'))
        self.assertFalse(any(call[1] in ('new-window', 'new-session', 'kill-pane') for call in self.tmux.calls))
        self.assertEqual(self.sends(), [[paths.TMUX, 'send-keys', '-t', '%7', '-l', 'claude --resume ' + THREAD],
                                        [paths.TMUX, 'send-keys', '-t', '%7', 'Enter']])
        # One tmux command list, so no other client command runs between the text and Enter.
        self.assertEqual(len([call for call in self.tmux.wrapped if "'send-keys'" in call[4]]), 1)
        self.assertEqual(self.tmux.panes['%7']['@chat_name'], 'Task')
        self.assertTrue(self.saved()['tabs'][THREAD]['reused'])

    def test_pane_that_is_not_a_restored_idle_shell_gets_a_new_window_beside_it(self):
        cases = {'program in foreground': ({}, {'pane_current_command': 'node'}),
                 'other folder': ({'cwd': '/srv/other'}, {'pane_current_command': 'zsh'}),
                 'output after the prompt (a draft)': ({}, {'pane_current_command': 'zsh', 'window_activity': '5022'}),
                 'copy mode': ({}, {'pane_current_command': 'zsh', 'pane_in_mode': '1'}),
                 'synchronized panes': ({}, {'pane_current_command': 'zsh', 'pane_synchronized': '1'}),
                 'input disabled': ({}, {'pane_current_command': 'zsh', 'pane_input_off': '1'}),
                 'continuum restore off': ({}, {'pane_current_command': 'zsh', 'restore': ''}),
                 'shell opened after the restore': ({}, {'pane_current_command': 'zsh', 'shell_start': 5100.0,
                                                         'window_activity': '5101'}),
                 'shell start unknown': ({}, {'pane_current_command': 'zsh', 'shell_start': None}),
                 'other position': ({'position': '3.0'}, {'pane_current_command': 'zsh'}),
                 'named tab': ({}, {'pane_current_command': 'zsh', '@chat_name': 'Notes'}),
                 'helper tab': ({}, {'pane_current_command': 'zsh', '@tether_role': 'advisor'})}
        for case, (changes, options) in cases.items():
            with self.subTest(case):
                self.setUp()
                tab = self._resume_beside_restored_pane(changes, **options)
                self.assertNotEqual(tab['pane'], '%7')
                self.assertEqual([call[1] for call in self.tmux.calls].count('new-window'), 1)
                self.assertTrue(all(call[3] != '%7' for call in self.sends()))
                self.assertIn('%7', self.tmux.panes)

    def test_reused_shell_stays_when_the_resume_command_exits(self):
        self._resume_beside_restored_pane(pane_current_command='zsh')
        self.entries = [dict(self.entry, id='%7', agent='shell', writable=False, thread=None)]
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'failed')
        self.assertIn('%7', self.tmux.panes)
        self.assertNotIn('kill-pane', [call[1] for call in self.tmux.calls])

    def test_launch_waits_while_continuum_may_still_restore(self):
        self.tick()
        self.tmux.lose('30:300')
        self.entries = []
        self.tmux.globals.update({'@continuum-restore': 'on', 'start_time': '5000'})
        self.tmux.add(dict(self.entry, id='%7', thread=None, position='3.0'))
        self.clock = 5000 + auto_resume.RESTORE_SECS - 1
        self.tick()
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')
        self.clock += 1
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')

    def test_a_clock_stepped_back_before_the_server_start_does_not_hold_resumes(self):
        self.tmux.globals.update({'@continuum-restore': 'on', 'start_time': '5000'})
        self.assertTrue(auto_resume._restoring(self.tmux, 5000))
        self.assertFalse(auto_resume._restoring(self.tmux, 5000 - 3600))

    def test_retry_of_a_reused_tab_keeps_the_old_pane_safe_until_a_new_pane_is_saved(self):
        self._resume_beside_restored_pane(pane_current_command='zsh')
        saved = self.saved()
        saved['tabs'][THREAD].update(state='failed')
        self.store(saved)
        self.assertEqual(auto_resume.retry(), 1)
        def interrupt(argv):
            if argv[1] == 'new-window':
                raise KeyboardInterrupt
        self.tmux.before = interrupt
        self.tmux.panes['%7']['window_activity'] = '9000'  # no longer a fresh restore: a new window is due
        self.entries = [dict(self.entry, id='%7', agent='shell', writable=False, thread=None)]
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertTrue(self.saved()['tabs'][THREAD]['reused'])
        self.tmux.before = lambda argv: None
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.assertIn('%7', self.tmux.panes)

    def test_close_or_new_shell_after_the_claim_gets_no_keys(self):
        cases = {'tab closed': lambda: auto_resume.forget_pane('%7', run=self.tmux, now=lambda: self.clock),
                 'shell replaced': lambda: self.tmux.panes['%7'].update(pane_pid='5151'),
                 'draft typed after the claim': lambda: self.tmux.panes['%7'].update(window_activity='5020'),
                 'copy mode after the claim': lambda: self.tmux.panes['%7'].update(pane_in_mode='1')}
        for case, change in cases.items():
            with self.subTest(case):
                self.setUp()
                def act(argv, change=change):
                    if argv[1] == 'set-option' and '@chat_name' in argv:
                        change()
                self.tmux.before = act
                self._resume_beside_restored_pane(pane_current_command='zsh')
                self.assertEqual(self.sends(), [])
                self.assertIn('%7', self.tmux.panes)

    def test_restored_shell_closed_during_lookup_is_not_used(self):
        def close(argv):
            if argv[1] == 'list-panes' and '-s' in argv:
                auto_resume.forget_pane('%7', run=self.tmux, now=lambda: self.clock)
        self.tmux.before = close
        tab = self._resume_beside_restored_pane(pane_current_command='zsh')
        self.assertNotEqual(tab['pane'], '%7')
        self.assertTrue(all(call[3] != '%7' for call in self.sends()))

    def _bystander(self):
        """A pane in another session, so tmux still lists panes after the test closes the tab's only pane."""
        self.tmux.add(dict(self.entry, id='%3', tmux_session='$9', label='other', thread=None))

    def typed(self):
        """The panes that got the resume command, one per resume (Enter can go as a second send-keys)."""
        return [call[3] for call in self.sends() if '-l' in call]

    def _close(self, pane):
        """A Tether close (helper_close.close_pane): forget the resume record, then end the pane."""
        self._bystander()
        auto_resume.forget_pane(pane, run=self.tmux, now=lambda: self.clock)
        self.tmux.panes.pop(pane, None)

    def _close_after_claim(self, close, when=lambda argv: argv[1] == 'set-option' and '@chat_name' in argv):
        """Resume beside a restored shell; close runs once, at the first tmux command that when picks."""
        done = []
        def act(argv):
            if not done and when(argv):
                done.append(argv)
                close()
        self.tmux.before = act
        self._resume_beside_restored_pane(pane_current_command='zsh')
        self.tmux.before = lambda argv: None
        self.assertTrue(done)

    def test_close_of_the_claimed_shell_before_the_keys_keeps_the_chat_for_a_new_pane(self):
        points = {'before the session lookup': lambda argv: argv[1] == 'display-message' and '#{session_id}' in argv,
                  'during the options': lambda argv: argv[1] == 'set-option' and '@chat_name' in argv}
        for point, when in points.items():
            with self.subTest(point):
                self.setUp()
                self._close_after_claim(lambda: self._close('%7'), when)
                self.assertEqual(self.sends(), [])
                tab = self.saved()['tabs'][THREAD]
                self.assertEqual((tab['state'], tab['pane'], tab['reused'], tab['error']), ('pending', '', False, ''))
                self.assertEqual(auto_resume.notice()['failed'], 0)
                self.tick()
                tab = self.saved()['tabs'][THREAD]
                self.assertEqual(tab['state'], 'resuming')
                self.assertNotIn(tab['pane'], ('', '%7'))
                self.assertEqual(self.typed(), [tab['pane']])

    def test_claimed_shell_ended_before_its_forget_keeps_the_chat(self):
        # A guarded close ends the pane first and forgets the record after (helper_close.close_pane).
        self._close_after_claim(lambda: self.tmux.panes.pop('%7'))
        self._bystander()
        auto_resume.forget_pane('%7', run=self.tmux, now=lambda: self.clock)
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['pane']), ('pending', ''))
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual(tab['state'], 'resuming')
        self.assertEqual(self.typed(), [tab['pane']])
        self.assertNotEqual(tab['pane'], '%7')

    def test_claimed_shell_that_exits_by_itself_before_the_keys_waits_for_a_new_pane(self):
        points = {'before the session lookup': lambda argv: argv[1] == 'display-message' and '#{session_id}' in argv,
                  'during the options': lambda argv: argv[1] == 'set-option' and '@chat_name' in argv,
                  'at the last check': lambda argv: argv[1] == 'display-message' and '#{pane_pid}' in argv[-1]
                  and '%7' in argv}
        for point, when in points.items():
            with self.subTest(point):
                self.setUp()
                self._close_after_claim(lambda: self.tmux.panes.pop('%7'), when)  # no close follows
                self.assertEqual(self.sends(), [])
                self._bystander()
                self.tick()  # the claimed shell is gone: no keys ever went, so the chat resumes in a new pane
                tab = self.saved()['tabs'][THREAD]
                self.assertEqual(auto_resume.notice()['failed'], 0)
                self.assertEqual(tab['state'], 'resuming')
                self.assertEqual(self.typed(), [tab['pane']])
                self.assertNotEqual(tab['pane'], '%7')

    def test_claimed_shell_that_stays_after_a_failed_launch_keeps_the_failure(self):
        def refuse(argv):  # the shell lives, but a write to it fails
            if argv[1] == 'set-option' and '@chat_name' in argv:
                raise subprocess.CalledProcessError(1, argv)
        self.tmux.before = refuse
        self._resume_beside_restored_pane(pane_current_command='zsh')
        self.tmux.before = lambda argv: None
        self._bystander()
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'failed')
        self.assertEqual(self.sends(), [])

    def _failed_before_the_keys(self):
        """A draft typed after the claim makes the last check refuse; verify then fails the claimed tab."""
        def type_draft(argv):
            if argv[1] == 'set-option' and '@chat_name' in argv and '%7' in argv:
                self.tmux.panes['%7']['window_activity'] = '9000'
        self.tmux.before = type_draft
        self._resume_beside_restored_pane(pane_current_command='zsh')
        self.tmux.before = lambda argv: None
        self.entries = [dict(self.entry, id='%7', agent='shell', writable=False, thread=None)]
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['pane'], tab['claimed']), ('failed', '%7', True))

    def test_server_loss_keeps_a_failure_from_before_the_keys(self):
        self._failed_before_the_keys()
        self.tmux.lose('40:400')
        self._bystander()
        self.entries = []
        self.tick()
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['pane'], tab['claimed']), ('failed', '', False))
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.assertEqual(self.sends(), [])

    def test_retried_tab_whose_shell_now_runs_a_program_closes_with_it(self):
        self._failed_before_the_keys()
        self.assertEqual(auto_resume.retry(), 1)
        self.entries = [dict(self.entry, id='%7', thread=None, pending_conversation=True)]
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['pane'], tab['claimed']), ('resuming', '%7', False))
        self._close('%7')
        self.assertEqual(self.saved()['tabs'], {})

    def test_retried_tab_found_open_elsewhere_closes_with_that_tab(self):
        self._failed_before_the_keys()
        self.assertEqual(auto_resume.retry(), 1)
        self._bystander()
        auto_resume.launch(entries=lambda: [dict(self.entry, id='%3', tmux_session='$9', label='other')],
                           run=self.tmux, now=lambda: self.clock, sleep=self.sleeps.append)
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['pane'], tab['claimed']), ('open', '%3', False))
        self._close('%3')
        self.assertEqual(self.saved()['tabs'], {})

    def test_close_right_after_the_launch_checks_for_one_still_counts(self):
        def fail_keys(argv):
            if argv[1] == 'send-keys' and '%7' in argv:
                raise subprocess.CalledProcessError(1, argv, '', 'send failed')
        real = auto_resume._drop_closed
        def close_after_check(*args, **kwargs):
            result = real(*args, **kwargs)
            self._close('%7')  # the close lands right after the launch looked for one
            return result
        self.tmux.before = fail_keys
        with patch.object(auto_resume, '_drop_closed', side_effect=close_after_check):
            self._resume_beside_restored_pane(pane_current_command='zsh')
        self.tmux.before = lambda argv: None
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['pane']), ('pending', ''))
        self.assertEqual(auto_resume.notice()['failed'], 0)

    def test_shell_that_ends_when_the_keys_fail_keeps_the_chat_from_a_waiting_close(self):
        closer = []
        def end_at_keys(argv):
            if argv[1] == 'send-keys' and '%7' in argv and not closer:
                self.tmux.panes.pop('%7')  # a guarded close ends the pane first
                self._bystander()
                closer.append(threading.Thread(target=auto_resume.forget_pane, args=('%7',),
                                               kwargs=dict(run=self.tmux, now=lambda: self.clock)))
                closer[0].start()  # its forget waits on _keys
                raise subprocess.CalledProcessError(1, argv, '', "can't find pane: %7")
        self.tmux.before = end_at_keys
        self._resume_beside_restored_pane(pane_current_command='zsh')
        self.tmux.before = lambda argv: None
        closer[0].join(5)
        self.assertFalse(closer[0].is_alive())
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['pane']), ('pending', ''))
        self.assertEqual(auto_resume.notice()['failed'], 0)
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual(tab['state'], 'resuming')
        self.assertNotEqual(tab['pane'], '%7')

    def test_close_of_the_reused_pane_after_the_keys_still_closes_the_chat(self):
        self._resume_beside_restored_pane(pane_current_command='zsh')
        self.assertEqual(len(self.resumes()), 1)
        self._close('%7')
        self.assertEqual(self.saved()['tabs'], {})
        self.tick()
        self.assertEqual(len(self.resumes()), 1)

    def test_close_that_waits_on_the_keys_still_closes_the_chat(self):
        closer = []
        def close_during_keys(argv):
            if argv[1] == 'send-keys' and not closer:
                closer.append(threading.Thread(target=self._close, args=('%7',)))
                closer[0].start()  # blocks on _keys until the keys are in
        self.tmux.before = close_during_keys
        self._resume_beside_restored_pane(pane_current_command='zsh')
        closer[0].join(5)
        self.assertFalse(closer[0].is_alive())
        self.assertEqual(self.saved()['tabs'], {})
        self.tick()
        self.assertEqual(len(self.resumes()), 1)

    def test_session_close_after_the_claim_still_closes_the_chat(self):
        def close_session():
            session = self.tmux.panes['%7']['session_id']
            auto_resume.forget_session(session, run=self.tmux, now=lambda: self.clock)
            self.tmux.panes = {pane: row for pane, row in self.tmux.panes.items() if row['session_id'] != session}
            self._bystander()
        self._close_after_claim(close_session)
        self.assertEqual(self.saved()['tabs'], {})
        self.tick()
        self.assertEqual(self.sends(), [])

    def test_claimed_shell_is_not_saved_as_the_chat_for_undo(self):
        seen = []
        self._close_after_claim(lambda: seen.append(auto_resume.saved_tab('%7')))
        self.assertEqual(seen, [None])
        self.assertEqual(auto_resume.saved_tab('%7')['thread'], THREAD)  # after the keys it is the chat

    def test_close_of_a_reused_pane_after_a_failed_resume_with_keys_closes_the_chat(self):
        cases = {'resume command exited': dict(agent='shell', writable=False, thread=None),
                 'agent never named its thread': dict(agent='claude', thread=None)}
        for case, entry in cases.items():
            with self.subTest(case):
                self.setUp()
                self._resume_beside_restored_pane(pane_current_command='zsh')
                self.entries = [dict(self.entry, id='%7', **entry)]
                self.clock += 5 * auto_resume.VERIFY_SECS
                self.tick()
                self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'failed')
                self.assertEqual(auto_resume.saved_tab('%7')['thread'], THREAD)
                self._close('%7')
                self.assertEqual(self.saved()['tabs'], {})

    def test_close_of_a_claimed_shell_after_a_failure_before_the_keys_resumes_in_a_new_pane(self):
        def type_draft(argv):  # a draft typed after the claim: the last check refuses the shell
            if argv[1] == 'set-option' and '@chat_name' in argv and '%7' in argv:
                self.tmux.panes['%7']['window_activity'] = '9000'
        self.tmux.before = type_draft
        self._resume_beside_restored_pane(pane_current_command='zsh')
        self.tmux.before = lambda argv: None
        self.entries = [dict(self.entry, id='%7', agent='shell', writable=False, thread=None)]
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'failed')
        self.assertIsNone(auto_resume.saved_tab('%7'))  # Undo of the close reopens a shell, not the chat
        self._close('%7')  # the shell never got the keys, so its failure was the shell's, not the chat's
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['pane']), ('pending', ''))
        self.entries = []
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual(tab['state'], 'resuming')
        self.assertEqual(self.typed(), [tab['pane']])
        self.assertNotEqual(tab['pane'], '%7')

    def test_retry_after_a_refused_claim_closes_the_chat_with_its_new_pane(self):
        def type_draft(argv):  # a draft typed after the claim: the last check refuses the shell
            if argv[1] == 'set-option' and '@chat_name' in argv and '%7' in argv:
                self.tmux.panes['%7']['window_activity'] = '9000'
        self.tmux.before = type_draft
        self._resume_beside_restored_pane(pane_current_command='zsh')
        self.tmux.before = lambda argv: None
        self.assertEqual(self.typed(), [])
        self.entries = [dict(self.entry, id='%7', agent='shell', writable=False, thread=None)]
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'failed')
        self.assertEqual(auto_resume.retry(), 1)
        self.tick()
        pane = self.saved()['tabs'][THREAD]['pane']
        self.assertEqual(self.typed(), [pane])
        self.assertNotEqual(pane, '%7')
        self._close(pane)  # the new window runs the chat: closing it closes the chat
        self.assertEqual(self.saved()['tabs'], {})

    def test_same_server_after_tether_reload_does_not_resume(self):
        self.tick()
        importlib.reload(auto_resume)
        self.tick()
        self.assertEqual(self.sends(), [])
        self.entries = []
        self.tick()
        self.clock += auto_resume.CLOSE_AFTER
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})

    def test_thread_already_open_elsewhere_is_not_launched(self):
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD]['state'] = 'pending'
        self.store(saved)
        self.entries = [dict(self.entry, id='%9')]
        auto_resume.launch(entries=lambda: self.entries, run=self.tmux, now=lambda: self.clock, sleep=self.sleeps.append)
        self.assertEqual(self.saved()['tabs'][THREAD]['pane'], '%9')
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'open')
        self.assertEqual(self.sends(), [])

    def test_new_server_id_saved_and_second_tick_does_not_launch_again(self):
        self.tick()
        self.restart()
        self.assertEqual(self.saved()['server'], '20:200')
        self.tick()
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')

    def test_resuming_saved_before_send_and_reload_cannot_launch_twice(self):
        self.tick()
        seen = []
        def before(argv):
            self.assertFalse(auto_resume._lock.locked())
            if argv[1] == 'send-keys':
                seen.append(self.saved()['tabs'][THREAD]['state'])
                importlib.reload(auto_resume)
        self.tmux.before = before
        self.restart()
        self.assertEqual(seen, ['resuming', 'resuming'])
        self.tick()
        self.assertEqual(len(self.sends()), 2)

    def test_missing_folder_fails_one_tab_persists_and_retry_launches_once(self):
        other = self.add(2, cwd='/Users/test/other')
        self.tick()
        self.isdir.side_effect = lambda folder: folder != '/Users/test'
        self.restart()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['error']), ('failed', 'Folder not found: /Users/test'))
        self.assertEqual(self.saved()['tabs'][other['thread']]['state'], 'resuming')
        self.tick()
        notice = auto_resume.notice()
        self.assertEqual(notice['failed'], 1)
        self.assertEqual(notice['tabs'][0]['thread'], THREAD)
        self.assertEqual(set(notice['tabs'][0]), {'thread', 'agent', 'name', 'folder', 'error', 'state'})
        self.isdir.side_effect = None
        self.assertEqual(auto_resume.retry(), 1)
        self.assertTrue(auto_resume._wake.is_set())
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.tick()
        self.assertEqual(len(self.sends()), 4)

    def test_run_exception_on_one_tab_does_not_stop_others(self):
        self.add(2, label='other', tmux_session='$2')
        self.tick()
        def fail(argv):
            if argv[1] == 'new-session' and argv[argv.index('-s') + 1] == 'other':
                raise OSError('launch failed')
        self.tmux.before = fail
        self.restart()
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.assertEqual(auto_resume.notice()['tabs'][0]['error'], 'launch failed')

    def test_timeout_shell_reads_error_and_kills_pane(self):
        self.tick()
        self.restart()
        tab = self.saved()['tabs'][THREAD]
        self.entries = [dict(self.entry, id=tab['pane'], agent='shell', writable=False, thread=None)]
        self.tmux.screen = '\n earlier\n\n  launcher failed: ' + 'x' * 200 + '\n\n'
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        failed = self.saved()['tabs'][THREAD]
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(failed['error'], ('launcher failed: ' + 'x' * 200)[:160])
        self.assertNotIn(tab['pane'], self.tmux.panes)

    # B615: pane and session ids restart at %0 and $0 on a new tmux server. A write meant for the old server must not
    # reach a pane of the new one that happens to have the same id.
    def replace_before(self, command, server='40:400', also=lambda argv: None):
        """Replace the tmux server right before the first matching command reaches tmux. command is a command name
        or a test of the argv. The new server has an unrelated pane, window or session with the id that command
        targets. Returns a dict that gets that id under 'pane'. also(argv) runs for every command first."""
        seen = {}
        matches = command if callable(command) else lambda argv: argv[1] == command

        def before(argv):
            also(argv)
            if matches(argv) and not seen:
                target = argv[argv.index('-t') + 1] if '-t' in argv else '%77'
                seen['pane'] = target
                # A command sent without a bound run is in calls already, and it runs on the new server.
                seen['calls'] = len(self.tmux.calls) - (1 if self.tmux.calls and self.tmux.calls[-1] is argv else 0)
                self.tmux.lose(server)
                pane = target if target.startswith('%') else '%77'
                self.tmux.panes[pane] = dict(
                    pane_id=pane, session_id=target if target.startswith('$') else '$77', session_name='mine',
                    window_id=target if target.startswith('@') else '@77', pane_current_path=self.entry['cwd'],
                    window_index='0', pane_index='0', pane_current_command='zsh')
                seen['panes'] = dict(self.tmux.panes)
        self.tmux.before = before
        return seen

    def assert_foreign_untouched(self, seen):
        self.assertIn('pane', seen, 'the server was not replaced')
        foreign = self.tmux.panes.get(seen['pane']) or self.tmux.panes.get('%77')
        self.assertIsNotNone(foreign, 'the foreign pane was killed')
        self.assertEqual(set(foreign), {'pane_id', 'session_id', 'session_name', 'window_id', 'pane_current_path',
                                        'window_index', 'pane_index', 'pane_current_command'})
        self.assertEqual(self.tmux.session_options, {}, 'a session option reached the new server')
        ran = [call for call in self.tmux.calls[seen['calls']:seen.get('until')] if call[-1] not in ('#{pid}:#{start_time}', auto_resume._OTHER)]
        self.assertEqual(ran, [], 'a command ran on the new server')

    def swap_done(self, seen):
        """Commands after this point may run on the new server: a later tick saw it."""
        seen['until'] = len(self.tmux.calls)

    def lose_beside(self, **options):
        """Lose the server. The new one has another pane in the tab's session, so the resume opens a new window."""
        self.tick()
        self.tmux.lose('30:300')
        self.entries = []
        self.tmux.add(dict(self.entry, id='%50', thread=None, position='5.0'), **options)

    def test_a_server_replaced_mid_launch_gets_no_write_on_a_reused_pane_id(self):
        for command in ('set-option', 'rename-window', 'send-keys'):
            with self.subTest(command):
                self.setUp()
                self.lose_beside()
                seen = self.replace_before(command)
                self.tick()  # sees the loss, then resumes the tab into a new window
                self.assert_foreign_untouched(seen)
                tab = self.saved()['tabs'][THREAD]
                # Not a failure: the server went away under the launch. The saved server stays the old one.
                self.assertEqual((tab['state'], tab['error']), ('pending', ''))
                self.assertEqual(self.saved()['server'], '30:300')
                self.tmux.before = lambda argv: None
                self.swap_done(seen)
                self.tick()  # the next tick sees the new server and resumes the tab there
                tab = self.saved()['tabs'][THREAD]
                self.assertEqual(tab['state'], 'resuming')
                self.assertNotEqual(tab['pane'], seen['pane'])
                self.assertEqual(self.saved()['server'], '40:400')
                self.assert_foreign_untouched(seen)

    def test_a_server_replaced_before_a_session_option_gets_none_on_the_same_session_id(self):
        for option in ('@project', '@groups'):
            with self.subTest(option):
                self.setUp()
                self.lose_beside()
                saved = self.saved()
                saved['tabs'][THREAD]['session_options'] = {'@project': 'project-1', '@groups': GROUPS}
                self.store(saved)
                seen = self.replace_before(lambda argv: argv[1] == 'set-option' and '-p' not in argv
                                           and argv[-2] == option)
                self.tick()
                self.assertTrue(seen['pane'].startswith('$'))
                self.assert_foreign_untouched(seen)
                self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')

    def test_a_server_replaced_before_the_new_window_opens_none_beside_its_window_id(self):
        self.lose_beside()
        seen = self.replace_before('new-window')
        self.tick()
        self.assertTrue(seen['pane'].startswith('@'))
        self.assertEqual(self.tmux.panes, seen['panes'], 'a window opened on the new server')
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')

    def test_a_server_replaced_before_a_launch_cleanup_kill_keeps_the_same_pane_id(self):
        def close_new_pane(argv):  # a close of the new pane right after its window opens
            if argv[1] == 'set-option' and '-p' in argv and not closes:
                closes.append(argv[argv.index('-t') + 1])
                auto_resume.forget_pane(closes[0], run=self.tmux, now=lambda: self.clock)

        def fail_rename(argv):
            if argv[1] == 'rename-window':
                raise OSError('rename failed')
        cases = {'closed before the window was saved': lambda: auto_resume._tombstones.__setitem__(
                     ('30:300', '%51'), self.clock + 30),
                 'closed before the keys': lambda: setattr(self, 'also', close_new_pane),
                 'failed after the window opened': lambda: setattr(self, 'also', fail_rename)}
        for case, arrange in cases.items():
            with self.subTest(case):
                self.setUp()
                closes, self.also = [], lambda argv: None
                self.lose_beside()
                self.tmux.next_id = 50
                arrange()
                seen = self.replace_before('kill-pane', also=lambda argv: self.also(argv))
                self.tick()
                self.assertEqual(seen['pane'], '%51')
                self.assert_foreign_untouched(seen)

    def test_a_server_replaced_before_the_verify_kill_keeps_the_pane_with_the_same_id(self):
        self.tick()
        self.restart()
        tab = self.saved()['tabs'][THREAD]
        self.entries = [dict(self.entry, id=tab['pane'], agent='shell', writable=False, thread=None)]
        self.clock += auto_resume.VERIFY_SECS
        seen = self.replace_before('kill-pane')
        self.tick()
        self.assertEqual(seen['pane'], tab['pane'])
        self.assert_foreign_untouched(seen)

    def test_a_close_on_an_unknown_server_blocks_the_pane_id_on_every_server(self):
        self.lose_beside()
        auto_resume._tombstones[(None, '%51')] = self.clock + 30
        self.tmux.next_id = 50
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})  # the person closed it: no resume, no failure
        self.assertNotIn('%51', self.tmux.panes)

    def test_a_session_name_like_a_tmux_client_error_is_not_a_server_change(self):
        # tmux quotes the session name in "can't find session: lost server"; only whole client lines count.
        for name in ('lost server', 'server exited', 'no server running'):
            with self.subTest(name):
                missing = lambda argv, **kwargs: subprocess.CompletedProcess(
                    argv, 1, '', "can't find session: " + name + '\n')
                result = auto_resume._bound(missing, '10:100')([paths.TMUX, 'list-panes', '-s', '-t', '=' + name + ':'])
                self.assertEqual(result.returncode, 1)

    def test_a_server_replaced_before_the_keys_into_a_restored_shell_gets_none(self):
        seen = self.replace_before('send-keys')
        tab = self._resume_beside_restored_pane(pane_current_command='zsh')
        self.assertEqual(seen['pane'], '%7')
        self.assert_foreign_untouched(seen)
        self.assertEqual((tab['state'], tab['error']), ('pending', ''))

    def test_a_server_replaced_after_the_launch_started_one_gets_no_keys(self):
        self.tick()
        self.tmux.lose()
        self.entries = []
        seen = self.replace_before('send-keys')
        self.tick()  # tmux is down: the launch starts a server with a new session, then that server is replaced
        self.assert_foreign_untouched(seen)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')
        self.assertEqual(self.saved()['server'], '20:200')  # the server the launch started, so the next tick sees the loss

    def test_a_server_replaced_during_verify_keeps_the_pane_with_the_same_id(self):
        for reused in (False, True):  # a reused restored shell is not killed, so only the screen read shows
            with self.subTest(reused=reused):
                self.setUp()
                self.tick()
                self.restart()
                saved = self.saved()
                saved['tabs'][THREAD]['reused'] = reused
                self.store(saved)
                tab = saved['tabs'][THREAD]
                self.entries = [dict(self.entry, id=tab['pane'], agent='shell', writable=False, thread=None)]
                self.clock += auto_resume.VERIFY_SECS
                seen = self.replace_before('capture-pane')
                self.tmux.screen = 'text of another pane'
                self.tick()
                self.assertEqual(seen['pane'], tab['pane'])
                self.assert_foreign_untouched(seen)
                self.assertEqual((self.saved()['tabs'][THREAD]['state'], self.saved()['tabs'][THREAD]['error']),
                                 ('resuming', ''))

    def test_a_close_on_the_old_server_does_not_block_the_same_pane_id_on_the_new_one(self):
        self.lose_beside()
        # A close on the old server named %51, the id the next new window gets on the new server.
        auto_resume._tombstones[('10:100', '%51')] = self.clock + 30
        self.tmux.next_id = 50
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['pane'], tab['state']), ('%51', 'resuming'))
        self.assertEqual(self.tmux.panes['%51'].get('keys'), ['claude --resume ' + THREAD, 'Enter'])

    def test_a_close_on_a_new_server_keeps_the_saved_tab_of_the_old_one(self):
        self.tick()
        self.tmux.lose('30:300')  # the next tick has not seen the new server yet
        self.tmux.add(dict(self.entry, thread=None))  # an unrelated %1 on the new server
        auto_resume.forget_pane('%1', run=self.tmux, now=lambda: self.clock)
        self.assertIn(THREAD, self.saved()['tabs'])
        self.assertIn(('30:300', '%1'), auto_resume._tombstones)
        self.assertNotIn(THREAD, auto_resume._tombstones)

    def test_a_session_close_on_a_new_server_tombstones_old_panes_on_the_old_server(self):
        other = self.add(2, label='main', tmux_session='$2')
        self.tick()
        saved = self.saved()
        # A launch that a server change stopped left the tab pending with the pane it recorded on the old server.
        saved['tabs'][THREAD].update(state='pending', pane='%11')
        self.store(saved)
        self.tmux.lose('30:300')  # no tick has seen the new server yet
        self.tmux.add(dict(self.entry, id='%40', thread=None, label='work', tmux_session='$7'))
        self.tmux.add(dict(self.entry, id='%50', thread=None, label='main', tmux_session='$50', position='5.0'))
        auto_resume.forget_session('$7', run=self.tmux, now=lambda: self.clock)  # the person closes "work" there
        self.tmux([paths.TMUX, 'kill-session', '-t', '$7'])
        self.assertNotIn(THREAD, self.saved()['tabs'])
        self.assertIn(('10:100', '%11'), auto_resume._tombstones)
        self.assertNotIn(('30:300', '%11'), auto_resume._tombstones)
        self.entries = []
        self.tmux.next_id = 10  # the next window on the new server is %11
        self.tick()
        tab = self.saved()['tabs'].get(other['thread'])
        self.assertEqual((tab or {}).get('state'), 'resuming', 'a tab of another session was dropped')
        self.assertIn('%11', self.tmux.panes)

    def test_a_session_close_with_no_known_server_blocks_the_tab_pane_everywhere(self):
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD].update(state='resuming', pane='%9')  # a pane the session list does not show
        self.store(saved)
        real = self.tmux.__call__

        def unknown(argv, **kwargs):
            if argv[-1] == '#{pid}:#{start_time}':
                return subprocess.CompletedProcess(argv, 1, '', 'server busy')
            return real(argv, **kwargs)
        auto_resume.forget_session('$1', run=unknown, now=lambda: self.clock)
        self.assertEqual(self.saved()['tabs'], {})
        self.assertIn((None, '%9'), auto_resume._tombstones)
        self.assertNotIn(('10:100', '%9'), auto_resume._tombstones)

    def test_a_close_on_a_new_server_does_not_detach_a_claimed_shell_of_the_old_one(self):
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD].update(state='resuming', pane='%7', reused=True, claimed=True, started=self.clock)
        self.store(saved)
        self.tmux.lose('30:300')  # no tick has seen the new server yet
        self.tmux.add(dict(self.entry, id='%7', thread=None))  # an unrelated %7 there
        auto_resume.forget_pane('%7', run=self.tmux, now=lambda: self.clock)
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['pane'], tab['claimed']), ('resuming', '%7', True))

    def test_a_close_when_tmux_cannot_tell_its_server_still_drops_the_tab(self):
        self.tick()
        real = self.tmux.__call__

        def unknown(argv, **kwargs):
            if argv[-1] == '#{pid}:#{start_time}':
                return subprocess.CompletedProcess(argv, 1, '', 'server busy')
            return real(argv, **kwargs)
        auto_resume.forget_pane('%1', run=unknown, now=lambda: self.clock)
        self.assertEqual(self.saved()['tabs'], {})
        self.assertIn((None, '%1'), auto_resume._tombstones)

    def test_an_unreadable_session_id_writes_no_session_options(self):
        # An empty -t names the current session, so @project and @groups would land in another session.
        self.tick()
        self.tmux.lose('30:300')
        self.entries = []
        self.tmux.add(dict(self.entry, id='%50', thread=None, position='5.0', tmux_session=''))
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['error']), ('failed', 'Could not read the tmux session of the resumed tab.'))
        self.assertFalse(any(call[1] == 'set-option' and '-p' not in call for call in self.tmux.calls))
        self.assertEqual(self.sends(), [])

    def test_a_server_replaced_before_each_launch_read_stops_the_launch(self):
        reads = {'session panes': lambda argv: argv[1] == 'list-panes' and argv[-1] == '#{pane_id}',
                 'restored shells': lambda argv: argv[1] == 'list-panes' and argv[-1] == auto_resume._RESTORED,
                 'continuum setting': lambda argv: argv[1] == 'show-options',
                 'session id': lambda argv: argv[1] == 'display-message' and argv[-1] == '#{session_id}',
                 'window of the source pane': lambda argv: argv[1] == 'display-message' and '#{window_id}' in argv[-1]}
        for case, read in reads.items():
            with self.subTest(case):
                self.setUp()
                self.lose_beside(**({'@continuum-restore': 'on'} if case == 'continuum setting' else {}))
                seen = self.replace_before(read)
                self.tick()
                self.assert_foreign_untouched(seen)
                self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')

    def test_a_server_replaced_before_the_shell_check_of_a_restored_shell_stops_the_launch(self):
        seen = self.replace_before(lambda argv: argv[1] == 'display-message' and '#{pane_pid}' in argv[-1])
        tab = self._resume_beside_restored_pane(pane_current_command='zsh')
        self.assert_foreign_untouched(seen)
        self.assertEqual(tab['state'], 'pending')

    def test_a_server_replaced_before_a_retry_reads_the_saved_pane_stops_the_launch(self):
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD].update(state='pending')  # a Retry: the tab still names its pane
        self.store(saved)
        self.entries = []
        seen = self.replace_before(lambda argv: argv[1] == 'list-panes' and '-a' in argv)
        auto_resume.launch(entries=lambda: self.entries, run=self.tmux, now=lambda: self.clock, sleep=self.sleeps.append)
        self.assert_foreign_untouched(seen)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')

    def test_a_server_replaced_before_a_new_session_on_a_known_server_starts_none(self):
        self.tick()
        self.tmux.lose('30:300')
        self.entries = []
        self.tmux.add(dict(self.entry, id='%50', thread=None, label='other', tmux_session='$50'))  # not the tab's session
        seen = self.replace_before('new-session')
        self.tick()
        self.assertEqual(self.tmux.panes, seen['panes'], 'a session started on the new server')
        self.assert_foreign_untouched(seen)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')

    def test_a_server_replaced_before_the_pane_list_of_a_tick_saves_nothing_from_it(self):
        self.tick()

        def before(argv):  # the new server has an unrelated %1 with its own name and icon
            if argv[1] == 'list-panes' and '-a' in argv and self.tmux.server == '10:100':
                self.tmux.lose('40:400')
                self.tmux.add(dict(self.entry, thread=None), **{'@chat_name': 'Foreign', '@chat_icon': 'skull'})
        self.tmux.before = before
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual((tab['name'], tab['options'].get('@chat_icon')), ('Task', None))

    def test_a_server_replaced_during_a_session_close_drops_no_tab_of_another_session(self):
        other = self.add(2, label='other', tmux_session='$2')
        self.tick()
        saved = self.saved()
        saved['tabs'][other['thread']].update(state='pending', pane='', session_id='')
        self.store(saved)

        def before(argv):  # the new server has an unrelated session $1 named "other"
            if argv[1] == 'display-message' and '-t' in argv and not self.tmux.server.startswith('40'):
                self.tmux.lose('40:400')
                self.tmux.add(dict(self.entry, id='%1', thread=None, label='other', tmux_session='$1'))
        self.tmux.before = before
        auto_resume.forget_session('$1', run=self.tmux, now=lambda: self.clock)  # raises nothing
        self.assertEqual(set(self.saved()['tabs']), {other['thread']})

    def test_launch_waits_for_a_tick_when_the_server_is_not_the_saved_one(self):
        cases = {'tmux up, none saved': None, 'another server saved': '10:100'}
        for case, saved_server in cases.items():
            with self.subTest(case):
                self.setUp()
                second = self.add(2, label='work', position='1.0')
                self.tick()
                saved = self.saved()
                saved['server'] = saved_server
                for tab in saved['tabs'].values():
                    tab.update(state='pending', pane='', session_id='')
                self.store(saved)
                self.tmux.lose('30:300')
                self.tmux.add(dict(self.entry, id='%50', thread=None, label='other', tmux_session='$50'))
                self.entries = []
                self.tmux.calls.clear()
                self.tmux.wrapped.clear()
                self.assertFalse(auto_resume.launch(entries=lambda: self.entries, run=self.tmux,
                                                    now=lambda: self.clock, sleep=self.sleeps.append))
                self.assertFalse(any(call[1] in ('new-session', 'new-window', 'send-keys') for call in self.tmux.calls))
                self.assertEqual({tab['state'] for tab in self.saved()['tabs'].values()}, {'pending'})
                self.assertEqual(self.sleeps, [], 'the pass went on to the next tab')
                self.assertEqual(self.saved()['server'], saved_server)
                # The pass ends at the first tab: one server check, then no tmux command at all.
                self.assertEqual(self.tmux.wrapped, [])
                self.assertEqual([call[-1] for call in self.tmux.calls].count('#{pid}:#{start_time}'), 1)

    def test_a_server_change_mid_launch_ends_the_pass(self):
        second = self.add(2, label='work', position='1.0')
        self.tick()
        self.tmux.lose('30:300')
        self.entries = []
        self.tmux.add(dict(self.entry, id='%50', thread=None, position='5.0'))
        seen = self.replace_before('send-keys')
        self.tick()
        self.assert_foreign_untouched(seen)
        self.assertEqual(self.sleeps, [], 'the pass went on to the next tab')
        self.assertEqual({tab['state'] for tab in self.saved()['tabs'].values()}, {'pending'})

    def test_a_launch_whose_server_was_set_meanwhile_sends_no_keys(self):
        self.tick()
        self.tmux.lose()
        self.entries = []

        def before(argv):  # something saves another server while the new session starts
            if argv[1] == 'new-session':
                auto_resume._edit(lambda saved: saved.update(server='99:999'))
        self.tmux.before = before
        self.tick()
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')

    def test_a_pane_closed_before_its_tab_was_saved_is_not_saved(self):
        auto_resume.forget_pane('%1', run=self.tmux, now=lambda: self.clock)
        self.assertEqual(set(auto_resume._tombstones), {('10:100', '%1')})
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})

    def test_a_command_without_its_marker_is_a_tmux_error_not_a_server_change(self):
        silent = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, '', '')
        result = auto_resume._bound(silent, '10:100')([paths.TMUX, 'kill-pane', '-t', '%1'])
        self.assertEqual((result.returncode, result.stderr), (1, 'tmux did not confirm the command.'))
        with self.assertRaises(subprocess.CalledProcessError):
            auto_resume._bound(silent, '10:100')([paths.TMUX, 'kill-pane', '-t', '%1'], check=True)
        # A window that opened but did not confirm fails the tab, so the next ticks open no more windows.
        self.lose_beside()

        def run(argv, **kwargs):
            result = self.tmux(argv, **kwargs)
            if argv[1] == 'if-shell' and "'new-window'" in argv[4]:
                return subprocess.CompletedProcess(argv, 0, '', '')
            return result
        for _ in range(3):
            auto_resume.tick(entries=lambda: self.entries, folder_of=lambda e: e['cwd'],
                             status_of=lambda e: {'state': 'Idle'}, display_dir=lambda e: e['cwd'],
                             run=run, now=lambda: self.clock, sleep=self.sleeps.append, on_change=self.changed)
            self.clock += auto_resume.TICK
        self.assertEqual([call[1] for call in self.tmux.calls].count('new-window'), 1)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'failed')

    def test_quoted_arguments_hold_no_raw_newline(self):
        # After a newline the tmux parser drops indentation, comments and a backslash newline, even inside quotes.
        for value in ('line\n  indented', 'line\n# comment\nnext', 'a\\\nb', 'line\n  # c', '\n', "x'\n'y"):
            with self.subTest(value=value):
                self.assertNotIn('\n', auto_resume._quote(value))
                self.assertEqual(FakeTmux.parse('x ' + auto_resume._quote(value)), [['x', value]])

    def test_bound_commands_quote_every_argument_for_the_tmux_parser(self):
        values = ["it's; #{pid} \"q\" $HOME ~ {}", '', ';x', 'tab\there', 'line\nbreak', '\\', '-t', 'line\n  # c']
        bound = auto_resume._bound(self.tmux, '10:100')
        for value in values:
            with self.subTest(value=value):
                bound([paths.TMUX, 'set-option', '-p', '-t', '%1', '@chat_name', value], check=True)
                self.assertEqual(self.tmux.panes['%1']['@chat_name'], value)
        self.assertEqual(bound([paths.TMUX, 'display-message', '-p', '-t', '%1', '#{session_id}']).stdout, '$1\n')
        with self.assertRaises(subprocess.CalledProcessError):
            bound([paths.TMUX, 'send-keys', '-t', '%404', 'Enter'], check=True)
        self.tmux.lose('30:300')
        with self.assertRaises(auto_resume.ServerChanged):
            bound([paths.TMUX, 'kill-pane', '-t', '%1'])
        self.tmux.lose()
        with self.assertRaises(auto_resume.ServerChanged):
            bound([paths.TMUX, 'kill-pane', '-t', '%1'])
        # tmux 3.4 says this when the server exits while the client connects.
        exited = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, '', 'server exited unexpectedly\n')
        with self.assertRaises(auto_resume.ServerChanged):
            auto_resume._bound(exited, '10:100')([paths.TMUX, 'kill-pane', '-t', '%1'])

    def test_pending_agent_gets_five_verify_periods_without_kill(self):
        self.tick()
        self.restart()
        pane = self.saved()['tabs'][THREAD]['pane']
        self.entries = [dict(self.entry, id=pane, thread='pending-123', pending_conversation=True)]
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')
        self.clock += 4 * auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'failed')
        self.assertIn(pane, self.tmux.panes)
        self.assertEqual(auto_resume.retry(), 1)
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual(tab['state'], 'resuming')
        self.assertEqual(tab['pane'], pane)
        self.assertEqual(tab['started'], self.clock)
        self.assertEqual(auto_resume.notice()['failed'], 0)
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual([call[1] for call in self.tmux.calls].count('new-session'), 1)
        self.assertFalse(any(call[1] == 'new-window' for call in self.tmux.calls))
        self.clock += 5 * auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.assertEqual(len(self.sends()), 2)
        self.assertIn(pane, self.tmux.panes)

    def test_retry_rechecks_a_live_agent_then_can_fail_again_or_resume_an_ended_pane(self):
        self.tick()
        self.restart()
        pane = self.saved()['tabs'][THREAD]['pane']
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.assertEqual(auto_resume.retry(), 1)
        self.tick()
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual([call[1] for call in self.tmux.calls].count('new-session'), 1)
        self.assertFalse(any(call[1] == 'new-window' for call in self.tmux.calls))
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual(tab['pane'], pane)
        self.assertEqual(tab['state'], 'resuming')
        self.assertEqual(tab['started'], self.clock)
        self.assertEqual(tab['error'], '')
        self.assertEqual(auto_resume.notice()['failed'], 0)
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.assertEqual(len(self.sends()), 2)
        self.tmux.add(dict(self.entry, id='%99', tmux_session='$99', label='other'))
        self.tmux.panes.pop(pane)
        self.assertEqual(auto_resume.retry(), 1)
        self.tick()
        self.assertEqual(len(self.sends()), 4)
        self.assertNotEqual(self.saved()['tabs'][THREAD]['pane'], pane)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')
        pane = self.saved()['tabs'][THREAD]['pane']
        saved = self.saved()
        saved['tabs'][THREAD]['state'] = 'failed'
        self.store(saved)
        self.entries = [dict(self.entry, id=pane, agent='shell', thread=None, writable=False)]
        self.assertEqual(auto_resume.retry(), 1)
        self.tick()
        self.assertEqual(len(self.sends()), 6)
        self.assertNotEqual(self.saved()['tabs'][THREAD]['pane'], pane)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')

    def test_missing_resuming_pane_fails_without_relaunch(self):
        self.tick()
        self.restart()
        self.tmux.panes.clear()
        # A live server can have another unrelated pane.
        self.tmux.add(dict(self.entry, id='%90', thread=None))
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'failed')
        self.assertEqual(len(self.sends()), 2)

    def test_conversation_not_found_fails(self):
        self.tick()
        self.find_chat.return_value = None
        self.restart()
        self.assertEqual(auto_resume.notice()['tabs'][0]['error'], 'Conversation not found.')
        self.assertEqual(self.sends(), [])

    def test_discovery_error_during_launch_waits_for_the_next_tick(self):
        # Discovery reads /proc, and a process can end during that walk. Tmux loss ends many processes.
        self.tick()
        self.tmux.lose()
        self.entries = []
        calls = []
        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise FileNotFoundError('/proc/1/stat')
            return self.entries
        ticks = dict(folder_of=lambda e: e['cwd'], status_of=lambda e: {'state': 'Idle'}, display_dir=lambda e: e['cwd'],
                     run=self.tmux, now=lambda: self.clock, sleep=self.sleeps.append, on_change=self.changed)
        auto_resume.tick(entries=flaky, **ticks)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')
        self.assertEqual(auto_resume.notice()['failed'], 0)
        self.assertEqual(self.sends(), [])
        auto_resume.tick(entries=flaky, **ticks)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')
        self.assertEqual(len(self.sends()), 2)

    def test_saved_transcript_counts_when_the_chat_list_hides_the_conversation(self):
        # The Past chats list leaves out `codex exec` threads, but such a thread can be open in a tab.
        transcript = self.cache / 'chat.jsonl'
        transcript.write_text('{}\n')
        self.entry['transcript'] = str(transcript)
        self.tick()
        self.find_chat.return_value = None
        self.restart()
        self.assertEqual(auto_resume.notice()['tabs'], [])
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual(self.saved()['tabs'][THREAD]['offset'], transcript.stat().st_size)

    def test_preference_off_clears_loss_and_turning_on_does_not_restore(self):
        self.tick()
        self.prefs['autoResume'] = False
        self.restart()
        self.assertEqual(self.saved()['tabs'], {})
        self.prefs['autoResume'] = True
        self.tick()
        self.assertEqual(self.sends(), [])

    def test_corrupt_snapshots_are_empty_repaired_atomically_and_private(self):
        for value in ('bad JSON', '[]', '{"version":1,"tabs":[]}',
                      '{"version":1,"server":null,"tabs":{"bad":{},"other":null}}',
                      '{"version":1,"server":[],"tabs":{}}', '\udcff'):
            with self.subTest(value=repr(value)):
                path = self.cache / 'open-tabs.json'
                path.write_bytes(value.encode('utf-8', errors='surrogateescape'))
                self.assertEqual(auto_resume.notice(), {'failed': 0, 'tabs': []})
                self.tick()
                self.assertIn(THREAD, self.saved()['tabs'])
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
                self.assertEqual(list(self.cache.glob('*.tmp')), [])

    def test_malformed_individual_rows_drop_without_losing_good_tab(self):
        self.tick()
        saved = self.saved()
        saved['tabs']['bad'] = []
        for number, change in enumerate(({'order': ['0', 1]}, {'started': 'bad'}, {'options': []},
                                         {'session_options': {'evil': 'value'}}, {'working': 1}, {'offset': -1},
                                         {'started': float('nan')}, {'missing_since': float('inf')}), 2):
            thread = f'{number:08x}-d9cb-469f-a165-70867728950e'
            saved['tabs'][thread] = dict(saved['tabs'][THREAD], thread=thread, **change)
        self.store(saved)
        with auto_resume._lock:
            self.assertEqual(set(auto_resume._read()['tabs']), {THREAD})

    def test_limit_twenty_then_automatically_resume_five_with_nineteen_gaps(self):
        for number in range(2, 26):
            self.add(number, label=f'work:{number}.0', position=f'{number}.0')
        self.tick()
        self.restart()
        self.assertEqual(len(self.sends()), 40)
        self.assertEqual(self.sleeps, [auto_resume.GAP] * 19)
        self.assertEqual(auto_resume.notice(), {'failed': 0, 'tabs': []})
        waiting = [tab for tab in self.saved()['tabs'].values() if tab['state'] == 'pending']
        self.assertEqual(len(waiting), 5)
        self.assertTrue(all(tab['error'] == '' for tab in waiting))
        self.tick()
        self.assertEqual(len(self.sends()), 40)
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(len(self.sends()), 50)
        self.tick()
        self.assertEqual(len(self.sends()), 50)

    def test_forty_four_tabs_resume_in_three_passes_once_each(self):
        for number in range(2, 45):
            self.add(number, label=f'work:{number}.0', position=f'{number}.0',
                     agent='codex' if number % 2 == 0 else 'claude')
        originals = {entry['thread']: entry for entry in self.entries}
        self.tick()
        self.restart()
        for total, gaps, waiting in ((20, 19, 24), (40, 38, 4), (44, 41, 0)):
            self.assertEqual(len(self.sends()), total * 2)
            self.assertEqual(self.sleeps, [auto_resume.GAP] * gaps)
            tabs = self.saved()['tabs']
            pending = [tab for tab in tabs.values() if tab['state'] == 'pending']
            self.assertEqual(len(pending), waiting)
            self.assertTrue(all(tab['error'] == '' for tab in pending))
            self.assertEqual(auto_resume.notice(), {'failed': 0, 'tabs': []})
            self.clock += auto_resume.VERIFY_SECS - 1
            self.tick()
            self.assertEqual(len(self.sends()), total * 2)
            self.entries = [dict(originals[thread], id=tab['pane'], tmux_session=tab['session_id'])
                            for thread, tab in tabs.items() if tab['state'] != 'pending']
            self.tick()
        self.assertEqual(len(self.sends()), 88)
        self.assertTrue(all(tab['state'] == 'open' for tab in self.saved()['tabs'].values()))
        for thread in originals:
            self.assertEqual(sum(thread in call[-1] for call in self.sends()), 1)

    def test_stuck_resuming_tab_blocks_at_fifty_nine_seconds_but_not_sixty(self):
        for number in range(2, 22):
            self.add(number, position=f'{number}.0')
        originals = {entry['thread']: entry for entry in self.entries}
        self.tick()
        self.restart()
        tabs = self.saved()['tabs']
        stuck = tabs[THREAD]
        self.entries = [dict(originals[thread], id=tab['pane'], tmux_session=tab['session_id'])
                        for thread, tab in tabs.items() if tab['state'] == 'resuming' and thread != THREAD]
        self.entries.append(dict(self.entry, id=stuck['pane'], thread='pending-123', pending_conversation=True))
        self.clock += 59
        self.tick()
        self.assertEqual(len(self.sends()), 40)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')
        self.clock += 1
        self.tick()
        self.assertEqual(len(self.sends()), 42)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')
        self.assertIn(stuck['pane'], self.tmux.panes)

    def test_waiting_tabs_are_not_notices_or_dismissed_and_still_resume(self):
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD].update(state='pending', pane='', session_id='')
        self.store(saved)
        self.entries = []
        self.assertEqual(auto_resume.notice(), {'failed': 0, 'tabs': []})
        self.assertEqual(auto_resume.dismiss(), 0)
        self.assertEqual(auto_resume.retry(), 0)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'pending')
        self.tick()
        self.assertEqual(len(self.sends()), 2)

    def test_notice_and_dismiss_touch_only_failures_among_waiting_tabs(self):
        failed = self.add(2)
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD].update(state='pending', pane='', session_id='')
        saved['tabs'][failed['thread']].update(state='failed', error='failed')
        self.store(saved)
        notice = auto_resume.notice()
        self.assertEqual(notice['failed'], 1)
        self.assertEqual([tab['thread'] for tab in notice['tabs']], [failed['thread']])
        self.assertEqual(auto_resume.dismiss(), 1)
        self.assertEqual(set(self.saved()['tabs']), {THREAD})
        self.entries = []
        self.tick()
        self.assertEqual(len(self.sends()), 2)

    def test_retry_twenty_five_failures_continues_without_another_retry(self):
        for number in range(2, 26):
            self.add(number, position=f'{number}.0')
        originals = {entry['thread']: entry for entry in self.entries}
        self.tick()
        saved = self.saved()
        for tab in saved['tabs'].values():
            tab.update(state='failed', error='failed', pane='', session_id='')
        self.store(saved)
        self.entries = []
        self.assertEqual(auto_resume.retry(), 25)
        self.tick()
        self.assertEqual(len(self.sends()), 40)
        self.assertEqual(self.sleeps, [auto_resume.GAP] * 19)
        self.assertEqual(auto_resume.notice(), {'failed': 0, 'tabs': []})
        self.clock += 59
        self.tick()
        self.assertEqual(len(self.sends()), 40)
        tabs = self.saved()['tabs']
        self.entries = [dict(originals[thread], id=tab['pane'], tmux_session=tab['session_id'])
                        for thread, tab in tabs.items() if tab['state'] == 'resuming']
        self.tick()
        self.assertEqual(len(self.sends()), 50)
        self.assertEqual(self.sleeps, [auto_resume.GAP] * 23)
        self.tick()
        self.assertEqual(len(self.sends()), 50)

    def test_retry_obeys_the_gate_of_an_existing_batch(self):
        for number in range(2, 22):
            self.add(number, position=f'{number}.0')
        self.tick()
        self.restart()
        saved = self.saved()
        waiting = next(tab for tab in saved['tabs'].values() if not tab['pane'])
        waiting.update(state='failed', error='failed')
        self.store(saved)
        self.assertEqual(auto_resume.retry(), 1)
        self.clock += 59
        self.tick()
        self.assertEqual(len(self.sends()), 40)
        self.clock += 1
        self.tick()
        self.assertEqual(len(self.sends()), 42)

    def test_old_deferred_snapshot_loads_pending_and_resumes_without_retry(self):
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD].update(state='deferred', error='Old limit message', pane='')
        self.store(saved)
        self.assertEqual(auto_resume.notice(), {'failed': 0, 'tabs': []})
        with auto_resume._lock:
            tab = auto_resume._read()['tabs'][THREAD]
        self.assertEqual((tab['state'], tab['error']), ('pending', ''))
        self.assertEqual(auto_resume.dismiss(), 0)
        self.assertEqual(auto_resume.retry(), 0)
        self.restart()
        self.assertEqual(len(self.sends()), 2)

    def test_preference_off_clears_waiting_tabs_before_the_next_batch(self):
        for number in range(2, 26):
            self.add(number)
        self.tick()
        self.restart()
        self.assertEqual(len(self.sends()), 40)
        self.prefs['autoResume'] = False
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})
        self.clock += auto_resume.VERIFY_SECS
        self.prefs['autoResume'] = True
        self.tick()
        self.assertEqual(len(self.sends()), 40)
        self.tick()
        self.assertEqual(len(self.sends()), 40)

    def test_unknown_tmux_leaves_snapshot_and_entries_untouched(self):
        self.tick()
        original = (self.cache / 'open-tabs.json').read_bytes()
        for response in (subprocess.TimeoutExpired('tmux', 5), OSError('unavailable'),
                         subprocess.CompletedProcess([], 1, '', 'permission denied'),
                         subprocess.CompletedProcess([], 1, '', 'error connecting to tmux (Permission denied)'),
                         subprocess.CompletedProcess([], 0, 'not-an-id', '')):
            with self.subTest(response=response), patch.object(auto_resume, '_entries') as entries:
                run = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
                auto_resume.tick(entries=[], folder_of=Mock(), status_of=Mock(), display_dir=Mock(), run=run)
                self.assertEqual((self.cache / 'open-tabs.json').read_bytes(), original)
                entries.assert_not_called()

    def test_both_no_server_error_forms_mean_loss(self):
        for text in ('no server running on /Users/test/tmux', 'error connecting to /Users/test/tmux (No such file or directory)'):
            run = Mock(return_value=subprocess.CompletedProcess([], 1, '', text))
            self.assertEqual(auto_resume.server_id(run=run), ('none', None))

    def test_discovery_race_to_different_server_skips_sync_and_launch(self):
        self.tick()
        original = self.saved()
        def entries():
            self.tmux.server = '40:400'
            return []
        auto_resume.tick(entries=entries, folder_of=Mock(), status_of=Mock(), display_dir=Mock(),
                         run=self.tmux, now=lambda: self.clock, sleep=self.sleeps.append)
        self.assertEqual(self.saved(), original)
        self.assertEqual(self.sends(), [])

    def test_close_during_discovery_blocks_the_stale_result(self):
        self.tick()
        def entries():
            auto_resume.forget_pane('%1', run=self.tmux, now=lambda: self.clock)
            return [self.entry]
        auto_resume.tick(entries=entries, folder_of=lambda e: e['cwd'], status_of=lambda e: {'state': 'Idle'},
                         display_dir=lambda e: e['cwd'], run=self.tmux, now=lambda: self.clock, sleep=self.sleeps.append)
        self.assertEqual(self.saved()['tabs'], {})

    def test_stopped_overlay_real_turns_and_non_turn_records(self):
        for agent, non_turns, turn in (
                ('claude', [{'type': 'user', 'isMeta': True}, {'type': 'assistant'}, {'type': 'session-owner'}],
                 {'type': 'user', 'message': {'role': 'user', 'content': 'next'}}),
                ('codex', [{'type': 'session_meta'}, {'type': 'event_msg', 'payload': {'type': 'token_count'}},
                           {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user'}}],
                 {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'next'}})):
            with self.subTest(agent=agent):
                self.store({'version': 1, 'server': '10:100', 'tabs': {}})
                transcript = self.cache / (agent + '.jsonl')
                transcript.write_text(json.dumps(turn) + '\n')
                self.entry.update(agent=agent, transcript=str(transcript))
                self.entries = [self.entry]
                self.tmux.server = '10:100'
                self.tmux.add(self.entry)
                self.states['%1'] = 'Working'
                self.tick()
                self.restart()
                tab = self.saved()['tabs'][THREAD]
                self.assertTrue(tab['stopped'])
                self.assertEqual(tab['offset'], transcript.stat().st_size)
                working = {'state': 'Working', 'approval': None}
                self.assertEqual(auto_resume.overlay(self.entry, working)['state'], 'Stopped')
                for state in ('Approval', 'Input needed'):
                    prompt = {'state': state}
                    self.assertIs(auto_resume.overlay(self.entry, prompt), prompt)
                with transcript.open('a') as stream:
                    for record in non_turns:
                        stream.write(json.dumps(record) + '\n')
                self.assertEqual(auto_resume.overlay(self.entry, working)['state'], 'Stopped')
                with transcript.open('a') as stream:
                    stream.write(json.dumps(turn) + '\n')
                self.assertIs(auto_resume.overlay(self.entry, working), working)
                self.assertFalse(self.saved()['tabs'][THREAD]['stopped'])

    def test_killed_claude_tool_result_keeps_stopped_until_user_prompt(self):
        transcript = self.cache / 'killed-tool.jsonl'
        transcript.write_text('')
        self.entry['transcript'] = str(transcript)
        self.states['%1'] = 'Working'
        self.tick()
        self.restart()
        tab = self.saved()['tabs'][THREAD]
        self.assertTrue(tab['stopped'])
        with transcript.open('a') as stream:
            stream.write('{"type":"user","message":{"role":"user","content":[{"type":"tool_result","content":"Exit code 137","is_error":true,"tool_use_id":"toolu_x"}]},"sourceToolAssistantUUID":"a","toolUseResult":"Error: Exit code 137"}\n')
            stream.write(json.dumps({'type': 'attachment'}) + '\n')
            stream.write(json.dumps({'type': 'cost-state'}) + '\n')
        idle = {'state': 'Idle'}
        self.assertEqual(auto_resume.overlay(self.entry, idle)['state'], 'Stopped')
        self.assertFalse(auto_resume.new_turn(agent='claude', transcript=transcript, offset=tab['offset']))
        self.assertTrue(self.saved()['tabs'][THREAD]['stopped'])
        with transcript.open('a') as stream:
            stream.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'continue'}}) + '\n')
        self.assertTrue(auto_resume.new_turn(agent='claude', transcript=transcript, offset=tab['offset']))
        self.assertIs(auto_resume.overlay(self.entry, idle), idle)
        self.assertFalse(self.saved()['tabs'][THREAD]['stopped'])

    def test_claude_new_turn_requires_user_prompt(self):
        path = self.cache / 'prompts.jsonl'
        tool = {'type': 'tool_result', 'content': 'Exit code 137'}
        text = {'type': 'text', 'text': 'continue'}
        image = {'type': 'image', 'source': {'type': 'base64', 'data': 'aGVsbG8='}}
        cases = [
            ('string', {'message': {'content': 'continue'}}, True),
            ('blank', {'message': {'content': ' \t\n'}}, False),
            ('empty string', {'message': {'content': ''}}, False),
            ('missing message', {}, False),
            ('null message', {'message': None}, False),
            ('missing content', {'message': {}}, False),
            ('null content', {'message': {'content': None}}, False),
            ('number content', {'message': {'content': 1}}, False),
            ('object content', {'message': {'content': text}}, False),
            ('empty list', {'message': {'content': []}}, False),
            ('tool only', {'message': {'content': [tool]}}, False),
            ('multiple tools', {'message': {'content': [tool, tool]}}, False),
            ('text', {'message': {'content': [text]}}, True),
            ('image', {'message': {'content': [image]}}, True),
            ('tool and text', {'message': {'content': [tool, text]}}, True),
            ('tool and image', {'message': {'content': [tool, image]}}, True),
            ('assistant', {'type': 'assistant', 'message': {'content': 'continue'}}, False),
        ]
        for flag in ('isMeta', 'isSidechain', 'isCompactSummary', 'isVisibleInTranscriptOnly'):
            cases.append((flag, {flag: True, 'message': {'content': 'continue'}}, False))
            cases.append((flag + ' false', {flag: False, 'message': {'content': 'continue'}}, True))
        for name, fields, expected in cases:
            with self.subTest(case=name):
                path.write_text(json.dumps({'type': 'user', **fields}) + '\n')
                self.assertEqual(auto_resume.new_turn(agent='claude', transcript=path, offset=0), expected)

    def test_idle_tab_is_not_overlaid_and_cache_does_not_parse_per_call(self):
        self.tick()
        idle = {'state': 'Idle'}
        with patch.object(auto_resume, '_read', wraps=auto_resume._read) as read:
            for _ in range(5):
                self.assertIs(auto_resume.overlay(self.entry, idle), idle)
            self.assertEqual(read.call_count, 1)

    def test_stopped_survives_sync_until_a_real_turn(self):
        self.states['%1'] = 'Working'
        self.tick()
        self.restart()
        pane = self.saved()['tabs'][THREAD]['pane']
        self.entries = [dict(self.entry, id=pane)]
        self.states[pane] = 'Working'
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual(tab['state'], 'open')
        self.assertTrue(tab['stopped'])
        self.assertFalse(tab['working'])

    def test_stopped_survives_a_second_loss_without_a_new_turn(self):
        self.states['%1'] = 'Working'
        self.tick()
        for _ in range(2):
            self.restart()
            pane = self.saved()['tabs'][THREAD]['pane']
            self.entries = [dict(self.entry, id=pane)]
            self.states[pane] = 'Working'
            self.tick()
            tab = self.saved()['tabs'][THREAD]
            self.assertEqual(tab['state'], 'open')
            self.assertTrue(tab['stopped'])
            self.assertFalse(tab['working'])
            self.assertEqual(auto_resume.overlay(self.entries[0], {'state': 'Working'})['state'], 'Stopped')

    def test_new_turn_reads_whole_lines_only_and_caps_at_four_mib(self):
        path = self.cache / 'turns.jsonl'
        record = json.dumps({'type': 'user', 'message': {'content': 'next'}})
        path.write_text(record)
        self.assertFalse(auto_resume.new_turn(agent='claude', transcript=path, offset=0))
        path.write_text(record + '\n')
        self.assertFalse(auto_resume.new_turn(agent='claude', transcript=path, offset=2))
        self.assertFalse(auto_resume.new_turn(agent='claude', transcript=path, offset=100))
        path.write_bytes(b'x' * (4 * 1024 * 1024) + b'\n' + record.encode() + b'\n')
        self.assertFalse(auto_resume.new_turn(agent='claude', transcript=path, offset=0))
        path.write_text('bad\n[]\nnull\n' + record + '\n')
        self.assertTrue(auto_resume.new_turn(agent='claude', transcript=path, offset=0))

    def test_only_supported_writable_uuid_conversations_are_saved(self):
        self.entries = [dict(self.entry, **fields) for fields in (
            {'agent': 'antigravity'}, {'agent': 'shell'}, {'writable': False}, {'pending_conversation': True},
            {'thread': 'pending-123'}, {'thread': None}, {'label': 'tether-shells'})]
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})

    def test_order_uses_discovered_position_for_a_zoomed_pane(self):
        self.entry['position'] = '2.1'
        self.tmux.panes['%1'].update(window_index='99', pane_index='0')
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['order'], [2, 1])

    def test_dismiss_removes_failures_permanently(self):
        self.tick()
        self.isdir.return_value = False
        self.restart()
        self.assertEqual(auto_resume.dismiss(), 1)
        self.assertEqual(auto_resume.dismiss(), 0)
        self.assertEqual(auto_resume.notice()['failed'], 0)
        self.isdir.return_value = True
        self.tick()
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.saved()['tabs'], {})

    def test_forget_mid_launch_does_not_reinsert_tab(self):
        self.tick()
        def forget(argv):
            if argv[1] == 'display-message' and argv[-1] == '#{session_id}':
                auto_resume.forget_pane(argv[argv.index('-t') + 1], run=self.tmux, now=lambda: self.clock)
        self.tmux.before = forget
        self.restart()
        self.assertEqual(self.saved()['tabs'], {})

    def _launch_into_new_window(self, act):
        """Lose the server while %1 stays, so the tab resumes in a new window beside it. act(argv) runs before
        each tmux call."""
        self.tick()
        self.tmux.before = act
        self.entries = []
        self.tmux.server = '30:300'
        self.tick()

    def test_close_of_the_new_window_before_the_keys_drops_the_tab_and_sends_nothing(self):
        # B614: the new window's id must be on the tab before the keys, so a close of that window finds it.
        closes = {
            'tab close': lambda pane: auto_resume.forget_pane(pane, run=self.tmux, now=lambda: self.clock),
            'session close': lambda pane: auto_resume.forget_session(
                self.tmux.panes[pane]['session_id'], run=self.tmux, now=lambda: self.clock),
        }
        for case, close in closes.items():
            for step in ('@chat_name', 'rename-window'):
                with self.subTest(case, step=step):
                    self.setUp()
                    def act(argv, close=close, step=step):
                        if step in argv and argv[argv.index('-t') + 1] != '%1':
                            close(argv[argv.index('-t') + 1])
                    self._launch_into_new_window(act)
                    self.assertEqual(self.sends(), [])
                    self.assertEqual(self.saved()['tabs'], {})
                    self.assertEqual(set(self.tmux.panes), {'%1'})
                    self.assertEqual(auto_resume.notice()['failed'], 0)

    def test_session_close_before_the_session_id_is_saved_drops_the_tab_and_sends_nothing(self):
        # The tab has the new pane but no session id yet, so only the tombstones show the close.
        for kill in (False, True):
            with self.subTest(kill_session=kill):
                self.setUp()
                def act(argv, kill=kill):
                    if (argv[1] == 'display-message' and argv[-1] == '#{session_id}'
                            and argv[argv.index('-t') + 1] != '%1'):
                        self.tmux.before = lambda argv: None
                        auto_resume.forget_session('$1', run=self.tmux, now=lambda: self.clock)
                        if kill:
                            self.tmux.panes.clear()  # the real close then kills the session
                self._launch_into_new_window(act)
                self.assertEqual(self.sends(), [])
                self.assertEqual(self.saved()['tabs'], {})
                self.assertEqual(auto_resume.notice()['failed'], 0)

    def test_session_close_before_the_session_id_of_a_restored_shell_is_saved_drops_the_tab(self):
        def act(argv):
            if argv[1] == 'display-message' and argv[-1] == '#{session_id}' and argv[argv.index('-t') + 1] == '%7':
                self.tmux.before = lambda argv: None
                auto_resume.forget_session('$1', run=self.tmux, now=lambda: self.clock)
        self.tmux.before = act
        self._resume_beside_restored_pane(pane_current_command='zsh')
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.saved()['tabs'], {})
        self.assertEqual(auto_resume.notice()['failed'], 0)
        self.assertIn('%7', self.tmux.panes)  # the restored shell is not ours to remove

    def test_window_closed_before_its_id_is_saved_drops_the_tab_and_sends_nothing(self):
        created = []
        original = auto_resume.new_window_after
        def new_window(*args, **kwargs):
            pane = original(*args, **kwargs)
            created.append(pane)
            auto_resume.forget_pane(pane, run=self.tmux, now=lambda: self.clock)  # the close beats the save
            return pane
        with patch.object(auto_resume, 'new_window_after', side_effect=new_window):
            self._launch_into_new_window(lambda argv: None)
        self.assertEqual(len(created), 1)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.saved()['tabs'], {})
        self.assertNotIn(created[0], self.tmux.panes)

    def _close_during_the_key_check(self, launch):
        """B614: a close that starts after the last check must wait for the keys, then remove the tab.
        The close runs in another thread; the gate lock reports when the close reaches it, so no timing is used."""
        reached, held = threading.Event(), []
        gate = auto_resume._keys
        class Gate:
            def __enter__(self):
                if threading.current_thread() is not threading.main_thread():
                    held.append(gate.locked())  # the launch must hold the gate while the close arrives
                    reached.set()
                return gate.__enter__()
            def __exit__(self, *exc):
                return gate.__exit__(*exc)
        self.enterContext(patch.object(auto_resume, '_keys', Gate()))
        order, closers = [], []
        def close(pane):
            auto_resume.forget_pane(pane, run=self.tmux, now=lambda: self.clock)
            order.append('closed')
        def act(argv):
            if argv[1] == 'send-keys':
                if not closers:
                    closer = threading.Thread(target=close, args=(argv[3],))
                    closers.append(closer)
                    self.addCleanup(closer.join, 10)
                    closer.start()
                    self.assertTrue(reached.wait(10))  # a bound for a failure, not a wait to pass
                order.append('keys')
        launch(act)
        self.assertEqual(len(closers), 1)
        closers[0].join(10)
        self.assertFalse(closers[0].is_alive())
        self.assertEqual(held, [True])
        self.assertEqual(order[-1], 'closed')
        self.assertIn('keys', order)
        self.assertNotIn('closed', order[:-1])
        self.assertEqual(self.saved()['tabs'], {})

    def test_close_during_the_key_check_of_a_new_window_waits_until_the_keys_are_in(self):
        self._close_during_the_key_check(self._launch_into_new_window)

    def test_close_during_the_key_check_of_a_restored_shell_waits_until_the_keys_are_in(self):
        def launch(act):
            self.tmux.before = act
            self._resume_beside_restored_pane(pane_current_command='zsh')
        self._close_during_the_key_check(launch)

    def test_send_failure_after_new_window_cleans_up_shell(self):
        self.tick()
        def fail(argv):
            if argv[1] == 'send-keys':
                raise subprocess.CalledProcessError(1, argv, stderr='failed')
        self.tmux.before = fail
        self.entries = []
        self.tmux.server = '30:300'
        self.tick()
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.assertEqual(set(self.tmux.panes), {'%1'})
        self.assertEqual([call[1] for call in self.tmux.calls].count('kill-pane'), 1)

    def test_new_session_options_failure_keeps_pane_and_retry_does_not_resume_twice(self):
        self.tick()
        with patch.object(auto_resume, '_options', side_effect=OSError('options failed')):
            self.restart()
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.assertEqual(auto_resume.notice()['tabs'][0]['error'], 'options failed')
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual(auto_resume.retry(), 1)
        self.tick()
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual([call[1] for call in self.tmux.calls].count('new-session'), 1)
        self.assertFalse(any(call[1] == 'new-window' for call in self.tmux.calls))
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual(tab['state'], 'resuming')
        self.assertIn(tab['pane'], self.tmux.panes)

    def test_failed_waits_for_retry_across_another_loss(self):
        self.tick()
        saved = self.saved()
        saved['tabs'][THREAD].update(state='failed', error='failed')
        self.store(saved)
        self.restart()
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'failed')
        self.assertEqual(self.sends(), [])

        # A new server can reuse the failed tab's former pane id.
        self.assertEqual(auto_resume.retry(), 1)
        self.tick()
        pane = self.saved()['tabs'][THREAD]['pane']
        self.clock += auto_resume.VERIFY_SECS
        self.tick()
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.tmux.lose('30:300')
        self.tmux.add(dict(self.entry, id=pane, tmux_session='$99', label='other'))
        self.entries = [dict(self.entry, id=pane, tmux_session='$99', label='other',
                             thread='pending-other', pending_conversation=True)]
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['pane'], '')
        self.assertEqual(auto_resume.retry(), 1)
        self.tick()
        tab = self.saved()['tabs'][THREAD]
        self.assertEqual(tab['state'], 'resuming')
        self.assertNotEqual(tab['pane'], pane)
        self.assertEqual(len(self.sends()), 4)

    def test_loss_clears_panes_and_session_ids_in_all_states_and_forget_keeps_unrelated_tabs(self):
        for number in range(2, 6):
            self.add(number)
        self.tick()
        saved = self.saved()
        for tab, state in zip(saved['tabs'].values(), ('open', 'pending', 'resuming', 'failed', 'pending')):
            tab['state'] = state
        self.store(saved)
        self.tmux.lose()
        self.entries = []
        with patch.object(auto_resume, 'launch', return_value=False):
            self.tick()
        self.assertTrue(all(tab['pane'] == '' for tab in self.saved()['tabs'].values()))
        self.assertTrue(all(tab['session_id'] == '' for tab in self.saved()['tabs'].values()))
        auto_resume.forget_session('$other', run=self.tmux, now=lambda: self.clock)
        auto_resume.forget_pane('', run=self.tmux, now=lambda: self.clock)
        self.assertEqual(len(self.saved()['tabs']), 5)

    def test_idle_tick_does_not_write_and_failed_atomic_write_leaves_no_temp(self):
        self.tick()
        with patch.object(auto_resume, '_write', wraps=auto_resume._write) as write:
            self.tick()
            write.assert_not_called()
        with patch.object(auto_resume.os, 'replace', side_effect=OSError('disk')):
            auto_resume.forget_pane('%1', run=self.tmux, now=lambda: self.clock)
        self.assertEqual(list(self.cache.glob('*.tmp')), [])

    def test_forget_swallows_disk_and_subprocess_failures(self):
        self.tick()
        with patch.object(auto_resume, '_write', side_effect=OSError('disk')):
            auto_resume.forget_pane('%1', run=self.tmux)
        auto_resume.forget_session('$1', run=Mock(side_effect=subprocess.TimeoutExpired('tmux', 5)))
        self.assertEqual(self.saved()['tabs'], {})

    def test_bad_session_name_fails_without_a_command(self):
        self.entry['label'] = 'bad.name'
        self.tmux.add(self.entry)
        self.tick()
        self.restart()
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.assertEqual(self.sends(), [])

    def test_snapshot_read_error_is_empty(self):
        self.tick()
        with patch.object(Path, 'open', side_effect=PermissionError('denied')):
            self.assertEqual(auto_resume.notice(), {'failed': 0, 'tabs': []})

    def test_saved_row_with_no_pane_does_not_count_as_open(self):
        self.tick()
        self.tmux.lose()
        self.entries = [dict(self.entry, id='saved', label='Last chat', agent='codex', writable=False)]
        self.tick()
        self.assertTrue(any(call[1] == 'new-session' for call in self.tmux.calls))
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual(self.saved()['tabs'][THREAD]['state'], 'resuming')

    def test_unknown_folder_keeps_the_tab_and_fails_at_resume(self):
        self.entry['cwd'] = None
        self.tick()
        self.assertEqual(self.saved()['tabs'][THREAD]['folder'], '')
        self.isdir.return_value = False
        self.restart()
        self.assertEqual(auto_resume.notice()['failed'], 1)

    def test_turning_the_preference_off_clears_the_notice_and_a_retry(self):
        self.tick()
        self.isdir.return_value = False
        self.restart()
        self.assertEqual(auto_resume.notice()['failed'], 1)
        self.prefs['autoResume'] = False
        auto_resume.retry()
        self.tick()
        self.assertEqual(self.saved()['tabs'], {})
        self.assertEqual(auto_resume.notice()['failed'], 0)

    def test_loss_off_removes_all_states(self):
        for number in range(2, 6):
            self.add(number)
        self.tick()
        saved = self.saved()
        for tab, state in zip(list(saved['tabs'].values())[1:], ('pending', 'resuming', 'pending', 'failed')):
            tab['state'] = state
        self.store(saved)
        self.prefs['autoResume'] = False
        self.restart()
        self.assertEqual(self.saved()['tabs'], {})

    def handler(self, *, method='POST', payload=None, path='/mobile/api/auto-resume', headers=None, denied=False):
        handler = object.__new__(server.Handler)
        handler.command, handler.path = method, path
        encoded = json.dumps(payload or {}).encode()
        handler.rfile, handler.wfile = io.BytesIO(encoded), io.BytesIO()
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                           'Content-Length': str(len(encoded)), **(headers or {})}
        handler.deny = Mock(return_value=denied)
        handler.respond = Mock()
        return handler

    def test_sessions_route_carries_the_notice_only_when_a_tab_failed(self):
        self.tick()
        def listing():
            handler = self.handler(method='GET', path='/mobile/api/sessions')
            with patch.object(server, 'sessions', return_value=[]), \
                    patch.object(server, 'settings', return_value={'thread': None}):
                server.LISTING_CACHE.update(generation=None)  # a new list on each call, not the one-second shared one
                handler.do_GET()
            return json.loads(handler.respond.call_args.args[1])
        self.assertNotIn('auto_resume', listing())
        self.isdir.return_value = False
        self.restart()
        self.assertEqual(listing()['auto_resume'], auto_resume.notice())
        self.assertEqual(listing()['auto_resume']['failed'], 1)

    def test_notice_retry_dismiss_routes_and_bad_action(self):
        self.tick()
        self.isdir.return_value = False
        self.restart()
        handler = self.handler(method='GET')
        handler.do_GET()
        self.assertEqual(handler.respond.call_args.args, (200, auto_resume.notice()))
        handler = self.handler(payload={'action': 'wrong'})
        handler.do_POST()
        self.assertEqual(handler.respond.call_args.args, (400, {'error': 'Choose retry or dismiss.'}))
        handler = self.handler(payload={'action': 'retry'})
        handler.do_POST()
        self.assertEqual(handler.respond.call_args.args, (200, {'count': 1}))
        saved = self.saved()
        saved['tabs'][THREAD]['state'] = 'failed'
        self.store(saved)
        handler = self.handler(payload={'action': 'dismiss'})
        handler.do_POST()
        self.assertEqual(handler.respond.call_args.args, (200, {'count': 1}))

    def test_routes_keep_auth_origin_and_write_header_checks(self):
        with patch.object(server.auto_resume, 'retry') as retry, patch.object(server.auto_resume, 'notice') as notice:
            handler = self.handler(method='GET', denied=True)
            handler.do_GET()
            notice.assert_not_called()
            handler = self.handler(payload={'action': 'retry'}, denied=True)
            handler.do_POST()
            retry.assert_not_called()
            for headers in ({'Origin': 'http://evil.test'}, {'X-Codex-Mobile': ''}):
                handler = self.handler(payload={'action': 'retry'}, headers=headers)
                handler.do_POST()
                self.assertEqual(handler.respond.call_args.args[0], 403)
                retry.assert_not_called()

    def test_successful_post_invalidates_session_cache(self):
        handler = self.handler()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        with patch.object(server, 'forget_sessions') as forget:
            server.Handler.respond(handler, 200, {'count': 1})
        forget.assert_called_once_with()

    def test_delete_forgets_pane_and_session_before_kill(self):
        for path, payload, pane in (('/mobile/api/session', {'pane': '%1'}, True),
                                    ('/mobile/api/tmux-sessions', {'session': '$1'}, False)):
            with self.subTest(path=path):
                self.entries = [self.entry]
                self.tmux.add(self.entry)
                self.tick()
                def before(argv):
                    if argv[1] in ('kill-pane', 'kill-session'):
                        self.assertEqual(self.saved()['tabs'], {})
                self.tmux.before = before
                handler = self.handler(method='DELETE', path=path, payload=payload)
                with patch.object(server.subprocess, 'run', self.tmux):
                    handler.do_DELETE()
                self.assertEqual(handler.respond.call_args.args[0], 200)
                self.tmux.before = lambda argv: None
                auto_resume._tombstones.clear()

    def test_shared_status_applies_overlay_only_to_fresh_status_and_chat_agrees(self):
        self.states['%1'] = 'Working'
        self.tick()
        self.restart()
        with patch.object(server, 'STATUS_CACHE', {}), \
                patch.object(server, 'live_status', return_value={'state': 'Working'}) as status, \
                patch.object(server, 'track'):
            self.assertEqual(server.shared_status(self.entry)['state'], 'Stopped')
            self.assertEqual(server.shared_status(self.entry)['state'], 'Stopped')
            status.assert_called_once_with(self.entry)
        with patch.object(server, 'live_status', return_value={'state': 'Working'}), \
                patch.object(server, 'snapshot', return_value={}), \
                patch.object(server.continuations, 'decorate', side_effect=lambda entry, data: data):
            self.assertEqual(server.chat_payload(self.entry)['state'], 'Stopped')
