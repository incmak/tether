import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from collections import deque
import contextlib
import hashlib
import io
import json
import os
import subprocess
from pathlib import Path
from datetime import datetime, timezone
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

import agent_reminder_cli
import op_log
import paths
import prefs_sync
import reminders
import tether_zone
import urgent_ping

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc).timestamp()  # 17:30 IST


class Handler:
    def __init__(self, path):
        self.path, self.sent = path, None

    def respond(self, status, body):
        self.sent = (status, body)


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / 'reminders'
        self.enterContext(mock.patch.object(prefs_sync, 'FILE', Path(temp.name) / 'prefs.json'))
        patcher = mock.patch.dict(os.environ, {'TETHER_REMINDERS': str(self.folder)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def add(self, text='Check usage', due=NOW + 3600, **extra):
        return reminders.add(text, due, now=NOW, **extra)

    def stored(self):
        return json.loads((self.folder / 'reminders.json').read_text())


class StoreTests(Base):
    def test_folder_comes_from_paths_with_env_override(self):
        self.assertEqual(paths.reminders(), self.folder)
        with mock.patch.dict(os.environ, {'TETHER_REMINDERS': ''}):
            self.assertEqual(paths.reminders(), paths.TETHER / 'reminders')

    def test_add_stores_utc_epoch_and_counts_ids(self):
        first = self.add(link={'pane': '%12', 'thread': 'abc-1', 'item': 'B224', 'project': 'tether'})
        second = self.add('Second')
        self.assertEqual((first['id'], second['id']), ('R1', 'R2'))
        self.assertEqual(first['state'], 'scheduled')
        self.assertEqual(first['occ'], 1)
        self.assertEqual(first['link'], {'pane': '%12', 'thread': 'abc-1', 'item': 'B224', 'project': 'tether'})
        data = self.stored()
        self.assertEqual((data['version'], data['next']), (2, 3))
        self.assertEqual(data['reminders'][0]['due'], NOW + 3600)
        self.assertEqual(os.stat(self.folder).st_mode & 0o777, 0o700)

    def test_add_refuses_bad_input(self):
        for text, due, link in (('', NOW + 60, None), ('   ', NOW + 60, None), ('x' * 501, NOW + 60, None),
                                ('ok', NOW - 1, None), ('ok', NOW, None), ('ok', 'tomorrow', None),
                                ('ok', True, None), ('ok', float('nan'), None), ('ok', NOW + 6 * 366 * 86400, None),
                                ('ok', NOW + 60, {'pane': 'x; rm'}), ('ok', NOW + 60, {'item': '../B1'}),
                                ('ok', NOW + 60, {'project': 'a/b'}), ('ok', NOW + 60, 'pane')):
            with self.subTest(text=text[:5], due=due, link=link), self.assertRaises(reminders.ReminderError):
                reminders.add(text, due, now=NOW, link=link)
        self.assertFalse((self.folder / 'reminders.json').exists())

    def test_source_needs_a_key_and_label_and_is_public(self):
        for source in ('todo', {}, {'key': 'todo:xyz'}, {'key': 'x\ny', 'label': 'label'},
                       {'key': 'todo:xyz', 'label': ' '}, {'key': 'todo:xyz', 'label': 1}):
            with self.subTest(source=source), self.assertRaises(reminders.ReminderError):
                self.add(source=source)
        source = {'key': 'todo:abc_+=', 'label': 'Microsoft To Do'}
        self.assertEqual(self.add(source=source)['source'], source)
        self.assertEqual(reminders.listing(NOW)['reminders'][0]['source'], source)

    def test_sourced_reminders_cannot_repeat(self):
        source = {'key': 'todo:task', 'label': 'Microsoft To Do'}
        for due, rule in ((NOW + 3600, 'week'), (1e100, {'every': 'month'})):
            with self.subTest(rule=rule), self.assertRaises(reminders.ReminderError) as error:
                self.add(source=source, due=due, repeat=rule)
            self.assertEqual((error.exception.status, str(error.exception)), (400, 'A linked reminder cannot repeat.'))

    def test_add_refuses_a_second_open_reminder_for_the_same_key(self):
        source = {'key': 'todo:task', 'label': 'Microsoft To Do'}
        first = self.add(source=source)
        with self.assertRaises(reminders.ReminderError) as duplicate:
            self.add(source=dict(source, label='To Do'))
        self.assertEqual(duplicate.exception.status, 409)
        self.assertEqual(reminders.listing(NOW)['reminders'], [first])

    def test_open_reminder_blocks_restore_of_a_newer_id_and_reopening_done_history(self):
        source = {'key': 'todo:task', 'label': 'Microsoft To Do'}
        first = self.add(source=source)
        reminders.change(first['id'], 'delete', now=NOW)
        second = self.add(source=source)
        reminders.change(second['id'], 'delete', now=NOW)
        self.assertEqual(reminders.restore(first['id'], now=NOW), first)
        with self.assertRaises(reminders.ReminderError) as conflict:
            reminders.restore(second['id'], now=NOW)
        self.assertEqual((conflict.exception.status, str(conflict.exception)),
                         (409, 'This task already has an open reminder.'))
        self.assertEqual([r['id'] for r in reminders.listing(NOW)['deleted']], [second['id']])

        reminders.change(first['id'], 'done', {'occ': first['occ']}, now=NOW)
        self.assertEqual(reminders.restore(second['id'], now=NOW), second)
        for action, body in (('reopen', {}), ('edit', {'due': NOW + 7200})):
            with self.subTest(action=action), self.assertRaises(reminders.ReminderError) as blocked:
                reminders.change(first['id'], action, body, now=NOW)
            self.assertEqual(blocked.exception.status, 409)
        self.assertEqual([(r['id'], r['state']) for r in reminders.listing(NOW)['reminders']],
                         [(first['id'], 'done'), (second['id'], 'scheduled')])

    def test_sourced_reminders_skip_ping_but_still_fire_and_push(self):
        when = NOW + 60
        linked = self.add(due=when, source={'key': 'todo:a', 'label': 'Microsoft To Do'})
        manual = self.add(due=when)
        push = mock.Mock(return_value=True)
        ping = mock.Mock(return_value=True)
        self.assertEqual(reminders.tick({'push': push, 'ping': ping}, now=when),
                         [(linked['id'], 'push'), (manual['id'], 'push'), (manual['id'], 'ping')])
        self.assertEqual([call.args[0]['id'] for call in push.call_args_list], [linked['id'], manual['id']])
        self.assertEqual(ping.call_args.args[0]['id'], manual['id'])
        self.assertEqual([row['state'] for row in reminders.listing(when)['reminders']], ['due', 'due'])

    def test_thread_without_pane_is_dropped(self):
        self.assertIsNone(self.add(link={'thread': 'abc'})['link'])

    def test_ids_are_not_reused_after_delete(self):
        self.add()
        second = self.add()
        reminders.change(second['id'], 'delete', now=NOW)
        self.assertEqual(self.add()['id'], 'R3')

    def test_bad_records_are_skipped_and_a_broken_file_is_an_error(self):
        self.folder.mkdir()
        (self.folder / 'reminders.json').write_text(json.dumps({'reminders': [
            {'id': 'R4', 'text': 'kept', 'due': NOW, 'state': 'due'}, {'id': 'x', 'text': 'bad'}, 'junk']}))
        listed = reminders.listing(now=NOW)['reminders']
        self.assertEqual([r['id'] for r in listed], ['R4'])
        self.assertEqual(self.add()['id'], 'R5')
        (self.folder / 'reminders.json').write_text('{broken')
        with self.assertRaises(reminders.ReminderError) as caught:
            reminders.listing()
        self.assertEqual(caught.exception.status, 500)

    def test_only_the_newest_done_reminders_are_kept(self):
        for at in range(reminders.DONE_KEPT + 3):
            reminders.change(self.add(f'n{at}')['id'], 'done', {'occ': 1}, now=NOW + at)
        kept = {r['text'] for r in self.stored()['reminders']}
        self.assertEqual(len(kept), reminders.DONE_KEPT)
        self.assertNotIn('n0', kept)
        self.assertIn(f'n{reminders.DONE_KEPT + 2}', kept)


class StateTests(Base):
    def test_done_and_reopen(self):
        rid = self.add()['id']
        done = reminders.change(rid, 'done', {'occ': 1}, now=NOW + 10)
        self.assertEqual((done['state'], done['done_at']), ('done', NOW + 10))
        reopened = reminders.change(rid, 'reopen', now=NOW + 20)
        self.assertEqual((reopened['state'], reopened['occ']), ('scheduled', 2))  # still in the future
        reminders.change(rid, 'done', {'occ': 2}, now=NOW + 30)
        again = reminders.change(rid, 'reopen', now=NOW + 7200)
        self.assertEqual((again['state'], again['done_at']), ('due', None))
        self.assertEqual(again['occ'], 2)
        self.assertEqual(reminders.tick({'push': mock.Mock(return_value=True)}, now=NOW + 7201), [(rid, 'push')])

    def test_reopen_keeps_each_channels_delivery_state(self):
        rid = self.add(due=NOW + 60)['id']
        push = mock.Mock(side_effect=[False, True])
        ping = mock.Mock(return_value=True)
        channels = {'push': push, 'ping': ping}
        self.assertEqual(reminders.tick(channels, now=NOW + 60), [(rid, 'ping')])
        reminders.change(rid, 'done', {'occ': 1}, now=NOW + 61)
        reopened = reminders.change(rid, 'reopen', now=NOW + 62)
        self.assertEqual(reopened['occ'], 1)
        self.assertEqual(reminders.tick(channels, now=NOW + 89), [])
        self.assertEqual(reminders.tick(channels, now=NOW + 90), [(rid, 'push')])
        self.assertEqual(reminders.tick(channels, now=NOW + 91), [])
        self.assertEqual(push.call_count, 2)
        ping.assert_called_once()

    def test_snooze_schedules_again_and_counts(self):
        rid = self.add(due=NOW + 60)['id']
        reminders.tick({'push': lambda r: True}, now=NOW + 61)
        snoozed = reminders.change(rid, 'snooze', {'occ': 1, 'until': NOW + 4000}, now=NOW + 70)
        self.assertEqual((snoozed['state'], snoozed['due'], snoozed['snoozes'], snoozed['fired_at']),
                         ('scheduled', NOW + 4000, 1, None))
        deliver = mock.Mock(return_value=True)
        self.assertEqual(snoozed['occ'], 2)
        self.assertEqual(self.stored()['reminders'][0]['sent'], [])
        self.assertEqual(reminders.tick({'push': deliver}, now=NOW + 4000), [(rid, 'push')])
        with self.assertRaises(reminders.ReminderError):
            reminders.change(rid, 'snooze', {'occ': 2, 'until': NOW}, now=NOW + 4001)  # in the past
        reminders.change(rid, 'done', {'occ': 2}, now=NOW + 4002)
        with self.assertRaises(reminders.ReminderError) as caught:
            reminders.change(rid, 'snooze', {'occ': 2, 'until': NOW + 9000}, now=NOW + 4003)
        self.assertEqual(caught.exception.status, 409)

    def test_edit_text_link_and_time(self):
        rid = self.add(due=NOW + 60)['id']
        reminders.tick({'push': lambda r: True}, now=NOW + 61)
        edited = reminders.change(rid, 'edit', {'text': ' New text ', 'link': {'item': 'B9'}}, now=NOW + 62)
        self.assertEqual((edited['text'], edited['link'], edited['state']), ('New text', {'item': 'B9'}, 'due'))
        self.assertEqual(edited['occ'], 1)
        moved = reminders.change(rid, 'edit', {'due': NOW + 900}, now=NOW + 63)
        self.assertEqual((moved['state'], moved['due'], moved['snoozes']), ('scheduled', NOW + 900, 0))
        self.assertEqual(moved['occ'], 2)
        with self.assertRaises(reminders.ReminderError):
            reminders.change(rid, 'edit', {'text': ''}, now=NOW + 64)

    def test_delete_then_restore_keeps_the_same_record(self):
        rid = self.add(link={'item': 'B1'})['id']
        reminders.change(rid, 'snooze', {'occ': 1, 'until': NOW + 60}, now=NOW)
        reminders.tick({'push': lambda r: True, 'ping': lambda r: False}, now=NOW + 60)
        before = self.stored()['reminders'][0]
        self.assertEqual((before['occ'], before['state'], before['sent'], before['tries']),
                         (2, 'due', ['push'], {'ping': 1}))
        self.assertIsNone(reminders.change(rid, 'delete', now=NOW + 61))
        self.assertEqual(self.stored()['deleted'], [dict(before, deleted_at=NOW + 61)])
        self.assertEqual(reminders.listing(now=NOW + 61),
                         {'reminders': [], 'deleted': [dict(reminders.public(before), deleted_at=NOW + 61)],
                          'now': NOW + 61})
        restored = reminders.restore(rid, now=NOW + 62)
        self.assertEqual(restored, reminders.public(before))
        self.assertEqual(self.stored()['reminders'], [before])
        self.assertEqual(self.stored()['deleted'], [])
        self.assertEqual(reminders.restore(rid, now=NOW + 63), restored)  # no duplicate

    def test_restore_an_old_done_reminder_at_the_done_limit(self):
        rid = self.add()['id']
        done = reminders.change(rid, 'done', {'occ': 1}, now=NOW)
        reminders.change(rid, 'delete', now=NOW)
        for i in range(1, reminders.DONE_KEPT + 1):
            reminders.change(self.add()['id'], 'done', {'occ': 1}, now=NOW + i)
        self.assertEqual(reminders.restore(rid, now=NOW + 60), done)
        records = reminders.listing(now=NOW + 61)['reminders']
        self.assertEqual(len(records), reminders.DONE_KEPT)
        self.assertIn(done, records)

    def test_deleted_reminders_are_kept_for_30_days_without_a_count_cap(self):
        for i in range(25):
            rid = self.add(f'Deleted {i}')['id']
            reminders.change(rid, 'delete', now=NOW + i)
        first = reminders.restore('R1', now=NOW + 29 * 86400)
        self.assertEqual((first['id'], first['text']), ('R1', 'Deleted 0'))
        rid = self.add('Server clock moved back')['id']
        reminders.change(rid, 'delete', now=NOW + 1)
        self.assertEqual(len(self.stored()['deleted']), 25)
        cutoff = NOW + 30 * 86400
        expected = [f'R{i}' for i in range(25, 3, -1)]
        self.assertEqual([r['id'] for r in reminders.listing(now=cutoff + 2)['deleted']], expected)
        with self.assertRaises(reminders.ReminderError) as expired:
            reminders.restore('R3', now=cutoff + 2)
        self.assertEqual(expired.exception.status, 404)
        reminders.tick({}, now=cutoff + 24)
        self.assertEqual(self.stored()['deleted'], [])

    def test_snooze_requires_an_integer_duration_within_bounds(self):
        rid = self.add()['id']
        for seconds in (59, 60.0, True, '3600', None, 5 * 366 * 86400 + 1):
            with self.subTest(seconds=seconds), self.assertRaises(reminders.ReminderError):
                reminders.change(rid, 'snooze', {'occ': 1, 'for': seconds}, now=NOW)
        snoozed = reminders.change(rid, 'snooze', {'occ': 1, 'for': 60}, now=NOW)
        self.assertEqual((snoozed['due'], snoozed['occ']), (NOW + 60, 2))

    def test_unknown_ids(self):
        with self.assertRaises(reminders.ReminderError) as caught:
            reminders.change('R99', 'done', {'occ': 1})
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(reminders.ReminderError):
            reminders.change('../1', 'done', {'occ': 1})
        self.assertEqual(reminders.change(self.add()['id'].lower(), 'done', {'occ': 1}, now=NOW)['state'], 'done')


class TickTests(Base):
    def test_fires_once_at_its_time(self):
        rid = self.add(due=NOW + 60)['id']
        deliver = mock.Mock(return_value=True)
        channels = {'push': deliver}
        self.assertEqual(reminders.tick(channels, now=NOW + 59), [])
        self.assertEqual(reminders.tick(channels, now=NOW + 61), [(rid, 'push')])
        self.assertEqual(reminders.tick(channels, now=NOW + 63), [])
        sent = deliver.call_args.args[0]
        self.assertEqual((sent['id'], sent['state'], sent['late']), (rid, 'due', False))
        stored = self.stored()['reminders'][0]
        self.assertEqual((stored['state'], stored['fired_at'], stored['sent']), ('due', NOW + 61, ['push']))

    def test_concurrent_ticks_claim_each_channel_once(self):
        rid = self.add(due=NOW + 60)['id']
        entered, release = threading.Event(), threading.Event()
        results = []

        def slow_send(_record):
            entered.set()
            return release.wait(5)

        push = mock.Mock(side_effect=slow_send)
        ping = mock.Mock(return_value=True)
        channels = {'push': push, 'ping': ping}
        first = threading.Thread(target=lambda: results.extend(reminders.tick(channels, now=NOW + 60)))
        first.start()
        try:
            self.assertTrue(entered.wait(2))
            # The other tick can send ping while push is still in flight.
            self.assertEqual(reminders.tick(channels, now=NOW + 60), [(rid, 'ping')])
        finally:
            release.set()
            first.join(2)
        self.assertFalse(first.is_alive())
        self.assertEqual(results, [(rid, 'push')])
        push.assert_called_once()
        ping.assert_called_once()
        self.assertEqual(self.stored()['reminders'][0]['sending'], {})

    def test_claim_survives_delete_restore_and_reopen_until_it_expires(self):
        rid = self.add(due=NOW + 60)['id']
        started = NOW + 60
        with self.assertRaises(SystemExit):
            reminders.tick({'push': mock.Mock(side_effect=SystemExit)}, now=started)
        expires = started + 120
        claim = {'push': {'until': expires}}
        self.assertEqual(self.stored()['reminders'][0].get('sending'), claim)
        reminders.change(rid, 'done', {'occ': 1}, now=started)
        reminders.change(rid, 'delete', now=started)
        self.assertEqual(self.stored()['deleted'][0]['sending'], claim)
        self.assertNotIn('sending', reminders.restore(rid, now=started))
        self.assertNotIn('sending', reminders.change(rid, 'reopen', now=started))
        self.assertEqual(self.stored()['reminders'][0]['sending'], claim)
        deliver = mock.Mock(return_value=True)
        self.assertEqual(reminders.tick({'push': deliver}, now=expires - 1), [])
        deliver.assert_not_called()
        self.assertEqual(reminders.tick({'push': deliver}, now=expires), [(rid, 'push')])
        deliver.assert_called_once()
        self.assertEqual(self.stored()['reminders'][0]['sending'], {})

    def test_missed_while_down_fires_late_on_start(self):
        rid = self.add(due=NOW + 60)['id']
        deliver = mock.Mock(return_value=True)
        self.assertEqual(reminders.tick({'push': deliver}, now=NOW + 3 * 3600), [(rid, 'push')])
        self.assertTrue(deliver.call_args.args[0]['late'])
        self.assertIn('late', reminders.payload(deliver.call_args.args[0], now=NOW + 3 * 3600)['body'])

    def test_only_the_failed_channel_is_retried_at_its_backoff(self):
        rid = self.add(due=NOW + 60)['id']
        push = mock.Mock(return_value=True)
        ping = mock.Mock(side_effect=[False, RuntimeError('ping down'), True])
        channels = {'push': push, 'ping': ping}
        self.assertEqual(reminders.tick(channels, now=NOW + 61), [(rid, 'push')])
        for before, at, sent, calls in ((90, 91, [], 2), (210, 211, [(rid, 'ping')], 3)):
            self.assertEqual(reminders.tick(channels, now=NOW + before), [])
            self.assertEqual(ping.call_count, calls - 1)
            self.assertEqual(reminders.tick(channels, now=NOW + at), sent)
            self.assertEqual(ping.call_count, calls)
        push.assert_called_once()
        self.assertFalse(ping.call_args.args[0]['late'])  # fired_at stays the first tick, within LATE

    def test_a_save_failure_repeats_only_the_unrecorded_channel(self):
        for failed, expected_calls in (('push', (2, 1)), ('ping', (1, 2))):
            with self.subTest(failed=failed):
                rid = self.add(due=NOW + 60)['id']
                channels = {'push': mock.Mock(return_value=True), 'ping': mock.Mock(return_value=True)}
                save = reminders._save

                def fail_once(data):
                    if failed in data['reminders'][-1]['sent']:
                        raise OSError('disk full')
                    save(data)

                with mock.patch.object(reminders, '_save', side_effect=fail_once), self.assertRaises(OSError):
                    reminders.tick(channels, now=NOW + 61)
                remaining = list(channels)[list(channels).index(failed):]
                self.assertEqual(reminders.tick({failed: channels[failed]}, now=NOW + 62), [])
                expires = NOW + 61 + 120
                self.assertEqual(reminders.tick(channels, now=expires), [(rid, channel) for channel in remaining])
                self.assertEqual(reminders.tick(channels, now=expires + 1), [])
                self.assertEqual(tuple(c.call_count for c in channels.values()), expected_calls)

    def test_failed_channel_stops_after_eight_tries_and_snooze_resets_it(self):
        rid = self.add(due=NOW + 60)['id']
        deliver = mock.Mock(return_value=False)
        channels = {'push': deliver}
        now = NOW + 60
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            for attempt, delay in enumerate((30, 120, 600, 1800, 1800, 1800, 1800), 1):
                self.assertEqual(reminders.tick(channels, now=now), [])
                self.assertEqual(self.stored()['reminders'][0]['retry_at'], {'push': now + delay})
                now += delay
                reminders.tick(channels, now=now - 1)
                self.assertEqual(deliver.call_count, attempt)
            self.assertEqual(reminders.tick(channels, now=now), [])
            self.assertEqual(reminders.tick(channels, now=now + 1800), [])
        self.assertEqual(deliver.call_count, 8)
        self.assertEqual(err.getvalue().splitlines(), [f'Reminder {rid} occurrence 1: push failed after 8 tries'])
        record = self.stored()['reminders'][0]
        self.assertEqual((record['sent'], record['tries']), (['push'], {'push': 8}))
        self.assertEqual(reminders.listing(now=now)['reminders'][0]['failed'], ['push'])
        reminders.change(rid, 'done', {'occ': 1}, now=now)
        reopened = reminders.change(rid, 'reopen', now=now)
        self.assertEqual(reopened['failed'], ['push'])
        ping = mock.Mock(return_value=True)
        self.assertEqual(reminders.tick({'push': deliver, 'ping': ping}, now=now), [(rid, 'ping')])
        self.assertEqual(deliver.call_count, 8)
        reminders.change(rid, 'snooze', {'occ': 1, 'for': 3600}, now=now)
        record = self.stored()['reminders'][0]
        self.assertEqual((record['occ'], record['sent'], record['tries'], record['retry_at'], record['failed']),
                         (2, [], {}, {}, []))

    def test_done_during_tick_is_skipped_by_the_other_sends(self):
        first = self.add('First', due=NOW + 60)['id']
        second = self.add('Second', due=NOW + 60)['id']

        def deliver(record):
            self.assertEqual(record['id'], first)
            reminders.change(first, 'done', {'occ': 1}, now=NOW + 61)
            reminders.change(second, 'done', {'occ': 1}, now=NOW + 61)
            return True

        push = mock.Mock(side_effect=deliver)
        ping = mock.Mock(return_value=True)
        self.assertEqual(reminders.tick({'push': push, 'ping': ping}, now=NOW + 61), [(first, 'push')])
        push.assert_called_once()
        ping.assert_not_called()
        self.assertEqual([(r['state'], r['sent']) for r in self.stored()['reminders']],
                         [('done', ['push']), ('done', [])])

    def test_snooze_during_send_does_not_record_delivery_on_the_new_occurrence(self):
        rid = self.add(due=NOW + 60)['id']

        def deliver(record):
            reminders.change(record['id'], 'snooze', {'occ': record['occ'], 'for': 3600}, now=NOW + 61)
            return True

        ping = mock.Mock(return_value=True)
        self.assertEqual(reminders.tick({'push': deliver, 'ping': ping}, now=NOW + 61), [(rid, 'push')])
        state = self.stored()['reminders'][0]
        self.assertEqual((state['occ'], state['state'], state['sent']), (2, 'scheduled', []))
        ping.assert_not_called()

    def test_delete_during_send_keeps_the_result_for_undo(self):
        rid = self.add(due=NOW + 60)['id']

        def deliver(record):
            reminders.change(record['id'], 'delete', now=NOW + 61)
            return True

        ping = mock.Mock(return_value=True)
        channels = {'push': mock.Mock(side_effect=deliver), 'ping': ping}
        self.assertEqual(reminders.tick(channels, now=NOW + 61), [(rid, 'push')])
        ping.assert_not_called()
        reminders.restore(rid, now=NOW + 62)
        self.assertEqual(reminders.tick(channels, now=NOW + 62), [(rid, 'ping')])
        channels['push'].assert_called_once()

    def test_legacy_delivered_reminder_is_not_resent(self):
        self.folder.mkdir()
        record = {'id': 'R7', 'text': 'Legacy', 'due': NOW, 'state': 'due', 'notified': True}
        (self.folder / 'reminders.json').write_text(json.dumps({'reminders': [record]}))
        self.assertEqual(reminders.listing(now=NOW)['reminders'][0]['occ'], 1)
        deliver = mock.Mock(return_value=True)
        self.assertEqual(reminders.tick({'push': deliver, 'ping': deliver}, now=NOW), [])
        deliver.assert_not_called()
        self.add()
        migrated = self.stored()['reminders'][0]
        self.assertEqual((migrated['occ'], migrated['sent']), (1, ['push', 'ping']))
        self.assertNotIn('notified', migrated)

    def test_payload_for_push(self):
        body = reminders.payload({'id': 'R3', 'text': 'Hi', 'due': NOW, 'late': False, 'occ': 2}, silent=True)
        self.assertEqual(body, {'title': 'Reminder', 'body': 'Hi', 'tag': 'reminder-R3', 'priority': 'urgent',
                                'silent': True, 'go': 'reminders', 'reminder': 'R3', 'occ': 2})

    def test_ticker_survives_errors(self):
        calls = []
        stop = threading.Event()
        def failing(*args):
            calls.append(1)
            if len(calls) >= 2:
                stop.set()
                raise SystemExit  # end the thread for the test
            raise ValueError('bad file')
        with mock.patch.object(reminders, 'tick', failing), contextlib.redirect_stdout(io.StringIO()):
            ticker = reminders.Ticker({'push': lambda r: True}, every=0.01)
            ticker.start()
            self.assertTrue(stop.wait(2))
            ticker.thread.join(2)
        self.assertEqual(len(calls), 2)

    def test_second_ticker_waits_for_the_same_store_scheduler_lock(self):
        first = reminders.Ticker({'push': None}, every=0.01)
        second = reminders.Ticker({'ping': None}, every=0.01)
        first_called, second_called = threading.Event(), threading.Event()
        release, contended = threading.Event(), threading.Event()
        flock = reminders.fcntl.flock

        def attempt_lock(*args):
            try:
                flock(*args)
            except BlockingIOError:
                contended.set()
                raise

        def run(channels):
            if channels is first.channels:
                first_called.set()
                release.wait(5)
            else:
                second_called.set()
            raise SystemExit

        with mock.patch.object(reminders, 'tick', run), mock.patch.object(reminders.fcntl, 'flock', attempt_lock):
            first.start()
            try:
                self.assertTrue(first_called.wait(2))
                second.start()
                self.assertTrue(contended.wait(2))
                self.assertFalse(second_called.is_set())
            finally:
                release.set()
                first.thread.join(2)
                if second.thread is not None:
                    second.thread.join(2)
        self.assertTrue(second_called.is_set())
        self.assertFalse(first.thread.is_alive())
        self.assertFalse(second.thread.is_alive())


class WhenTests(unittest.TestCase):
    def test_bare_times_match_shared_zone_cases(self):
        cases = Path(__file__).with_name('fixtures') / 'zone_bare_times.json'
        for row in json.loads(cases.read_text()):
            with self.subTest(**row), mock.patch.object(tether_zone, 'name', return_value=row['zone']):
                now = datetime.fromisoformat(row['now']).timestamp()
                expected = datetime.fromisoformat(row['expect']).timestamp()
                self.assertEqual(reminders.parse_when(row['typed'], now), expected)

    def test_tomorrow_clock_uses_the_first_fold_instant_or_shifts_through_the_gap(self):
        for zone, now, typed, expected in (
            ('America/New_York', '2026-10-31T15:00:00Z', '01:30', '2026-11-01T05:30:00Z'),
            ('America/New_York', '2026-03-07T07:30:00Z', '02:30', '2026-03-08T07:30:00Z'),
            ('Australia/Lord_Howe', '2026-10-02T16:00:00Z', '02:15', '2026-10-03T15:45:00Z'),
        ):
            with self.subTest(zone=zone, now=now), mock.patch.object(tether_zone, 'name', return_value=zone):
                self.assertEqual(reminders.parse_when(f'tomorrow {typed}', datetime.fromisoformat(now).timestamp()),
                                 datetime.fromisoformat(expected).timestamp())

    def test_first_reminder_time(self):
        self.assertEqual(reminders.parse_when('2026-11-19 10:00', now=NOW),
                         datetime(2026, 11, 19, 4, 30, tzinfo=timezone.utc).timestamp())

    def test_forms(self):
        ist = lambda *a: datetime(*a, tzinfo=tether_zone.zone()).timestamp()
        cases = {'in 2h': NOW + 7200, 'in 90m': NOW + 5400, 'in 1 day': NOW + 86400,
                 'tomorrow 10:00': ist(2026, 11, 19, 10, 0), 'tomorrow': ist(2026, 11, 19, 9, 0),
                 '18:00': ist(2026, 11, 18, 18, 0), '09:00': ist(2026, 11, 19, 9, 0),
                 '2026-11-24': ist(2026, 11, 24, 10, 0),
                 '2026-11-19T10:00+00:00': datetime(2026, 11, 19, 10, tzinfo=timezone.utc).timestamp(),
                 '2026-11-19T10:00': ist(2026, 11, 19, 10, 0)}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(reminders.parse_when(text, now=NOW), want)
        for bad in ('soon', 'tomorrow 25', '', 'in 2 weeks'):
            with self.subTest(bad=bad), self.assertRaises(reminders.ReminderError):
                reminders.parse_when(bad, now=NOW)

    def test_when_text(self):
        self.assertEqual(reminders.when_text(NOW + 600, now=NOW), '17:40')
        self.assertEqual(reminders.when_text(reminders.parse_when('tomorrow 10:00', now=NOW), now=NOW), 'tomorrow 10:00')
        self.assertEqual(reminders.when_text(NOW + 3 * 86400, now=NOW), 'Sat 21 Nov 17:30')


class HttpTests(Base):
    def call(self, action, body, now=NOW, *, headers=None):
        handler = Handler(f'{reminders.PREFIX}/{action}')
        handler.headers = headers or {}
        with mock.patch.object(reminders.time, 'time', return_value=now):
            reminders.serve(handler, body)
        return handler.sent

    def test_routes(self):
        self.assertTrue(reminders.handles('/mobile/api/reminders'))
        self.assertTrue(reminders.handles('/mobile/api/reminders/snooze?x=1'))
        self.assertFalse(reminders.handles('/mobile/api/reminders/other'))
        self.assertFalse(reminders.handles('/mobile/api/reminders/'))

    def test_add_list_and_errors(self):
        status, body = self.call('add', {'text': 'Call', 'due': NOW + 60, 'link': {'pane': '%3'}})
        self.assertEqual((status, body['reminder']['by'], body['reminder']['id']), (200, 'you', 'R1'))
        handler = Handler(reminders.PREFIX)
        reminders.get(handler)
        self.assertEqual([r['id'] for r in handler.sent[1]['reminders']], ['R1'])
        self.assertNotIn('notified', handler.sent[1]['reminders'][0])
        self.assertEqual(self.call('add', {'text': 'Call', 'due': NOW - 60})[0], 400)
        self.assertEqual(self.call('done', {'id': 'R7', 'occ': 1})[0], 404)
        self.assertEqual(self.call('snooze', {'id': 'R1', 'occ': 1, 'until': NOW + 600})[1]['reminder']['snoozes'], 1)
        status, body = self.call('delete', {'id': 'R1'})
        self.assertEqual((status, body), (200, {'reminder': None}))

    def test_add_and_edit_accept_a_repeat_object(self):
        due = reminders.parse_when('2027-01-31', now=NOW)
        status, body = self.call('add', {'text': 'Call', 'due': due,
                                         'repeat': {'every': 'month', 'interval': 3}})
        self.assertEqual(status, 200)
        rule = {'every': 'month', 'interval': 3, 'day': 31, 'anchor': due, 'zone': tether_zone.name()}
        self.assertEqual(body['reminder']['repeat'], rule)
        status, body = self.call('edit', {'id': body['reminder']['id'],
                                          'repeat': {'every': 'month', 'last_day': True}})
        self.assertEqual(status, 200)
        self.assertEqual(body['reminder']['repeat'], {
            'every': 'month', 'day': -1, 'anchor': due, 'zone': tether_zone.name()})
        self.assertEqual(self.call('add', {'text': 'Call', 'due': due,
                                           'repeat': {'every': 'month', 'day': 31}})[0], 400)

    def test_add_accepts_spoken_time_and_preserves_explicit_due(self):
        date = datetime(2026, 11, 24, 10, tzinfo=tether_zone.zone()).timestamp()
        for when, expected in (('2026-11-24 10:00', date), ('2026-11-24', date), ('in 2h', NOW + 7200)):
            with self.subTest(when=when):
                status, body = self.call('add', {'text': 'Call', 'when': when})
                self.assertEqual(status, 200)
                self.assertEqual(body['reminder']['due'], expected)
        status, body = self.call('add', {'text': 'Call', 'due': NOW + 600, 'when': 'later'})
        self.assertEqual(status, 200)
        self.assertEqual(body['reminder']['due'], NOW + 600)
        self.assertNotIn('due_local', body['reminder'])

    def test_add_rejects_invalid_or_past_spoken_time(self):
        self.assertEqual(self.call('add', {'text': 'Call', 'when': 'later'}), (400, {
            'error': 'Cannot read the time "later". Use "2026-11-19 10:00", "tomorrow 10:00" or "in 2h".'}))
        self.assertEqual(self.call('add', {'text': 'Call', 'when': '2026-11-17 10:00'}),
                         (400, {'error': 'Pick a time in the future.', 'code': 'time-passed'}))
        self.assertEqual(self.call('add', {'text': 'Call', 'when': 17}), (400, {'error': 'Pick a time.'}))
        self.assertFalse((self.folder / 'reminders.json').exists())

    def test_explicit_due_and_zone_save_the_submitted_instant_for_each_wall_vector(self):
        rows = json.loads((Path(__file__).parent / 'fixtures' / 'wall_time_vectors.json').read_text())
        for row in rows:
            zone, wall = row['zone'], datetime.fromisoformat(row['when'])
            tz = ZoneInfo(zone)
            # Use the later candidate in a fold so these requests need not agree with parse_when.
            due = tether_zone.wall_times(wall, tz)[-1]
            now = due - 7200
            local = {'zone': zone, 'offset': datetime.fromtimestamp(due, tz).utcoffset().total_seconds()}
            with mock.patch.object(tether_zone, 'name', return_value='UTC'):
                original = reminders.add('Edit this', due + 3600, repeat='week', now=now)
                with mock.patch.object(reminders, 'parse_when') as parse, \
                        mock.patch.object(tether_zone, 'wall_times') as resolve:
                    for action, fields in (('add', {'text': 'Add this', 'repeat': 'week'}),
                                           ('edit', {'id': original['id']})):
                        with self.subTest(action=action, **row):
                            status, reply = self.call(action, {'due': due, 'zone': zone, **fields}, now)
                            self.assertEqual(status, 200, reply)
                            saved = reply['reminder']
                            self.assertEqual(saved['due'], due)
                            self.assertEqual(saved.get('due_local'), local)
                            self.assertEqual(saved['repeat'], {'every': 'week', 'anchor': due, 'zone': zone})
                            stored = next(record for record in self.stored()['reminders'] if record['id'] == saved['id'])
                            self.assertEqual((stored['due'], stored['repeat']), (due, saved['repeat']))
                            parse.assert_not_called()
                            resolve.assert_not_called()

    def test_explicit_due_and_zone_validate_the_zone_and_keep_due_checks(self):
        original = self.add()
        before = self.stored()
        for action, fields in (('add', {'text': 'Call'}), ('edit', {'id': original['id']})):
            with self.subTest(action=action):
                self.assertEqual(self.call(action, {**fields, 'due': NOW + 60, 'zone': 'Invalid/Zone'}),
                                 (400, {'error': 'Pick a valid time zone.'}))
                self.assertEqual(self.call(action, {**fields, 'due': 'later', 'zone': 'UTC'}),
                                 (400, {'error': 'Pick a time.'}))
                self.assertEqual(self.call(action, {**fields, 'due': NOW - 60, 'zone': 'UTC'}),
                                 (400, {'error': 'Pick a time in the future.', 'code': 'time-passed'}))
                self.assertEqual(self.stored(), before)

    def test_queued_explicit_due_and_zone_save_as_sent_late_and_replay_the_same_receipt(self):
        body = {'text': 'Call', 'due': NOW - 60, 'zone': 'Asia/Kolkata', 'created': NOW - 120}
        headers = {'X-Tether-Op': '12345678-1234-4321-9876-0123456789ab',
                   'X-Tether-Op-Created': str(body['created'])}
        first = self.call('add', body, headers=headers)
        status, reply = first
        self.assertEqual(status, 200, reply)
        saved = reply['reminder']
        self.assertEqual((saved['due'], saved['state'], saved['late']), (body['due'], 'due', True))
        self.assertEqual(saved.get('due_local'), {'zone': body['zone'], 'offset': 19800})
        before = self.stored()
        self.assertEqual(self.call('add', body, NOW + 30, headers=headers), first)
        self.assertEqual(self.call('add', {**body, 'zone': 'UTC'}, NOW + 30, headers=headers), op_log.CONFLICT)
        self.assertEqual(self.stored(), before)

    def test_past_times_return_the_same_code_for_add_edit_and_snooze(self):
        _, body = self.call('add', {'text': 'Call', 'due': NOW + 60})
        record = body['reminder']
        change = {'id': record['id'], 'occ': record['occ']}
        created = NOW - 8 * 86400
        headers = {'X-Tether-Op': '12345678-1234-4321-9876-0123456789ab', 'X-Tether-Op-Created': str(NOW)}
        before = self.stored()
        for action, body in (
            ('add', {'text': 'Queued call', 'created': created, 'due': created + 600}),
            ('edit', {**change, 'due': NOW - 60}),
            ('snooze', {**change, 'until': NOW - 60}),
        ):
            with self.subTest(action=action):
                self.assertEqual(self.call(action, body, headers=headers),
                                 (400, {'error': 'Pick a time in the future.', 'code': 'time-passed'}))
                self.assertEqual(self.stored(), before)

    def test_typed_wall_time_preview_add_and_edit_use_the_requested_zone(self):
        cases = (
            ('America/Havana', '2026-10-31T16:00:00Z', '2026-11-01 01:30', None),
            ('Asia/Kolkata', '2026-10-31T16:00:00Z', '2026-11-01 01:30', '2026-10-31T20:00:00Z'),
            ('America/New_York', '2026-03-07T16:00:00Z', '2026-03-08 02:30', '2026-03-08T07:30:00Z'),
            ('America/New_York', '2026-10-31T16:00:00Z', '2026-11-01 01:30', '2026-11-01T05:30:00Z'),
            ('America/New_York', '2026-11-01T06:10:00Z', '01:30', '2026-11-01T06:30:00Z'),
        )
        self.assertTrue(reminders.handles(f'{reminders.PREFIX}/resolve'))
        for zone, ref, when, expected in cases:
            with self.subTest(zone=zone, when=when, ref=ref):
                now = datetime.fromisoformat(ref).timestamp()
                args = ['add', 'CLI', '--at', when, '--no-project']
                with mock.patch.object(tether_zone, 'name', return_value=zone), \
                        mock.patch.object(reminders.time, 'time', return_value=now), \
                        contextlib.redirect_stdout(io.StringIO()) as shown:
                    self.assertEqual(agent_reminder_cli.main(args), 0)
                due = self.stored()['reminders'][-1]['due']
                if expected:
                    self.assertEqual(due, datetime.fromisoformat(expected).timestamp())
                cli_stamp = datetime.fromtimestamp(due, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                self.assertIn(cli_stamp, shown.getvalue())
                offset = datetime.fromtimestamp(due, ZoneInfo(zone)).utcoffset().total_seconds()
                body = {'when': when, 'zone': zone}
                before = self.stored()
                with mock.patch.object(tether_zone, 'name', return_value='UTC'):
                    self.assertEqual(self.call('resolve', body, now), (
                        200, {'due': due, 'due_local': {'zone': zone, 'offset': offset}}))
                    self.assertEqual(self.stored(), before)
                    status, result = self.call('add', {**body, 'text': 'Form', 'repeat': 'week'}, now)
                    self.assertEqual(status, 200)
                    made = result['reminder']
                    self.assertEqual(made['due'], due)
                    self.assertEqual(made['repeat']['zone'], zone)
                    status, result = self.call('edit', {**body, 'id': made['id']}, now)
                    self.assertEqual((status, result['reminder']['occ']), (200, made['occ']))
                    change = {'when': '2027-01-01 10:00', 'zone': zone, 'id': made['id']}
                    status, result = self.call('edit', change, now)
                    self.assertEqual(status, 200)
                    self.assertEqual(result['reminder']['repeat']['zone'], zone)
                    self.assertEqual(result['reminder']['due'], datetime(2027, 1, 1, 10, tzinfo=ZoneInfo(zone)).timestamp())

    def test_resolve_keeps_iso_instants_and_returns_the_offset_at_each_instant(self):
        zone = 'America/Havana'
        for when, offset in (('2026-03-08T04:30:00.125Z', -18000), ('2026-03-08T05:30:00.125Z', -14400)):
            with self.subTest(when=when):
                self.assertEqual(self.call('resolve', {'when': when, 'zone': zone}), (
                    200, {'due': datetime.fromisoformat(when).timestamp(), 'due_local': {'zone': zone, 'offset': offset}}))

    def test_invalid_wall_time_leaves_state_alone_and_due_still_takes_precedence(self):
        made = self.add()
        body = {'when': '2026-11-19T10:00:00', 'zone': 'Invalid/Zone'}
        before = self.stored()
        self.assertEqual(self.call('resolve', body), (400, {'error': 'Pick a valid time zone.'}))
        self.assertEqual(self.call('edit', {**body, 'id': made['id']})[0], 400)
        self.assertEqual(self.stored(), before)
        status, result = self.call('edit', {**body, 'id': made['id'], 'due': NOW + 600})
        self.assertEqual((status, result['reminder']['due']), (200, NOW + 600))

    def test_queued_wall_time_keeps_the_direct_due_and_replays_the_same_receipt(self):
        cases = (
            ('America/New_York', '2026-03-08T02:30:00', '2026-03-07T16:00:00Z', '2026-03-08T07:30:00Z'),
            ('America/New_York', '01:30:00', '2026-11-01T06:10:00Z', '2026-11-01T06:30:00Z'),
        )
        for i, (zone, when, sent, expected) in enumerate(cases):
            with self.subTest(when=when):
                sent = datetime.fromisoformat(sent).timestamp()
                due = datetime.fromisoformat(expected).timestamp()
                body = {'text': f'Call {i}', 'when': when, 'zone': zone, 'repeat': 'week', 'created': sent}
                headers = {'X-Tether-Op': f'12345678-1234-4321-9876-0123456789a{i}', 'X-Tether-Op-Created': str(sent)}
                status, direct = self.call('add', body, sent)
                self.assertEqual(status, 200)
                status, queued = self.call('add', body, due + 3600, headers=headers)
                self.assertEqual(status, 200)
                self.assertEqual(queued['reminder']['due'], due)
                for field in ('due', 'due_local', 'text', 'repeat'):
                    self.assertEqual(queued['reminder'][field], direct['reminder'][field])
                self.assertEqual(queued['reminder']['state'], 'due')
                self.assertTrue(queued['reminder']['late'])
                before = self.stored()
                self.assertEqual(self.call('add', body, due + 7200, headers=headers), (200, queued))
                self.assertEqual(self.stored(), before)
                past = {**body, 'when': datetime.fromtimestamp(sent - 3600, ZoneInfo(zone)).replace(tzinfo=None).isoformat()}
                fresh_headers = {**headers, 'X-Tether-Op': 'a' + headers['X-Tether-Op'][1:]}
                self.assertEqual(self.call('add', past, sent, headers=fresh_headers),
                                 (400, {'error': 'Pick a time in the future.', 'code': 'time-passed'}))
                self.assertEqual(self.stored(), before)

    def test_pick_age_uses_server_click_time_despite_device_rollback(self):
        body = {'text': 'Call', 'pick': 'in 1 hour', 'picked_at': NOW - 1800, 'zone': 'Asia/Kolkata'}
        status, reply = self.call('add', body, headers={'X-Tether-Pick-Age': '0'})
        self.assertEqual(status, 200)
        self.assertEqual(reply['reminder']['due'], NOW + 3600)
        self.assertEqual(reply['reminder']['due_local'], {'zone': 'Asia/Kolkata', 'offset': 19800})

    def test_pick_age_accounts_for_elapsed_time_despite_wrong_clock_estimates(self):
        for skew in (-1800, 4 * 3600):
            with self.subTest(skew=skew):
                body = {'text': 'Call', 'pick': 'in 1 hour', 'picked_at': NOW + skew}
                status, reply = self.call('add', body, NOW + 5, headers={'X-Tether-Pick-Age': '5000'})
                self.assertEqual(status, 200)
                self.assertEqual(reply['reminder']['due'], NOW + 3600)

    def test_pick_age_wins_over_a_page_estimate_eight_seconds_early(self):
        click = datetime.fromisoformat('2026-11-19T00:00:05+05:30').timestamp()
        body = {'text': 'Call', 'pick': 'in 1 hour', 'picked_at': click - 8, 'zone': 'Asia/Kolkata'}
        status, reply = self.call('add', body, click + 1, headers={'X-Tether-Pick-Age': '1000'})
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply['reminder']['due'], click + 3600)

    def test_wall_pick_saves_the_displayed_day_after_midnight(self):
        received = datetime.fromisoformat('2026-11-19T00:00:02+05:30').timestamp()
        body = {'text': 'Call', 'when': '2026-11-19T10:00', 'zone': 'Asia/Kolkata', 'created': received - 3}
        headers = {'X-Tether-Op': '12345678-1234-4321-9876-0123456789ab',
                   'X-Tether-Op-Created': str(body['created'])}
        status, reply = self.call('add', body, received, headers=headers)
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply['reminder']['due'], datetime.fromisoformat('2026-11-19T10:00:00+05:30').timestamp())
        self.assertEqual(reply['reminder']['due_local'], {'zone': 'Asia/Kolkata', 'offset': 19800})

    def test_queued_evening_wall_pick_keeps_its_day_when_sent_late(self):
        created = datetime.fromisoformat('2026-11-19T17:59:58+05:30').timestamp()
        body = {'text': 'Call', 'when': '2026-11-19T18:00', 'zone': 'Asia/Kolkata', 'created': created}
        headers = {'X-Tether-Op': '12345678-1234-4321-9876-0123456789ab',
                   'X-Tether-Op-Created': str(created)}
        status, reply = self.call('add', body, created + 4, headers=headers)
        self.assertEqual(status, 200, reply)
        record = reply['reminder']
        self.assertEqual((record['due'], record['state'], record['late']), (created + 2, 'due', True))

    def test_pick_receive_time_precedes_the_store_lock_wait(self):
        handler = Handler(f'{reminders.PREFIX}/add')
        handler.headers = {'X-Tether-Op': '12345678-1234-4321-9876-0123456789ab',
                           'X-Tether-Op-Created': str(NOW), 'X-Tether-Pick-Age': '1000'}
        body = {'text': 'Call', 'pick': 'in 1 hour', 'picked_at': NOW + 10800}
        clock = NOW + 1
        waiting = threading.Event()
        locked = reminders._locked

        def wait_for_store():
            waiting.set()
            return locked()

        thread = threading.Thread(target=reminders.serve, args=(handler, body), daemon=True)
        with mock.patch.object(reminders.time, 'time', side_effect=lambda: clock), \
                mock.patch.object(reminders, '_locked', wait_for_store):
            try:
                with locked():
                    thread.start()
                    self.assertTrue(waiting.wait(5))
                    clock += 60
            finally:
                thread.join(5)
        self.assertFalse(thread.is_alive())
        status, reply = handler.sent
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply['reminder']['due'], NOW + 3600)
        self.assertEqual(reply['reminder']['created'], NOW + 61)

    def test_tomorrow_pick_uses_the_clicks_calendar_day_across_midnight(self):
        now = datetime.fromisoformat('2026-11-19T00:00:01+05:30').timestamp()
        body = {'text': 'Call', 'pick': 'tomorrow 10:00', 'picked_at': now, 'zone': 'Asia/Kolkata'}
        for age, day in [('3000', 19), ('500', 20)]:
            with self.subTest(age=age):
                status, reply = self.call('add', body, now, headers={'X-Tether-Pick-Age': age})
                self.assertEqual(status, 200)
                due = datetime(2026, 11, day, 10, tzinfo=ZoneInfo(body['zone'])).timestamp()
                self.assertEqual(reply['reminder']['due'], due)
                self.assertEqual(reply['reminder']['due_local'], {'zone': body['zone'], 'offset': 19800})

    def test_evening_pick_uses_the_default_zone_and_click_date(self):
        zone = ZoneInfo('America/New_York')
        body = {'text': 'Call', 'pick': 'today 18:00', 'picked_at': NOW, 'repeat': 'day'}
        with mock.patch.object(tether_zone, 'name', return_value=zone.key):
            status, reply = self.call('add', body, headers={'X-Tether-Pick-Age': '00000'})
        self.assertEqual(status, 200)
        due = datetime(2026, 11, 18, 18, tzinfo=zone).timestamp()
        self.assertEqual(reply['reminder']['due'], due)
        self.assertEqual(reply['reminder']['repeat']['zone'], zone.key)
        self.assertEqual(reply['reminder']['due_local'], {'zone': zone.key, 'offset': -18000})

    def test_old_queued_tomorrow_pick_uses_its_estimated_click_without_age(self):
        click = datetime.fromisoformat('2026-11-18T23:59:59+05:30').timestamp()
        body = {'text': 'Call', 'pick': 'tomorrow 10:00', 'picked_at': click, 'zone': 'Asia/Kolkata', 'created': click}
        headers = {'X-Tether-Op': '12345678-1234-4321-9876-0123456789ab', 'X-Tether-Op-Created': str(click)}
        status, reply = self.call('add', body, click + 3, headers=headers)
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply['reminder']['due'], datetime.fromisoformat('2026-11-19T10:00:00+05:30').timestamp())

    def test_pick_without_age_uses_the_original_estimate_within_bounds(self):
        body = {'text': 'Call', 'pick': 'in 1 hour', 'zone': 'UTC'}
        for picked_at in (NOW - 25.5, NOW + 60):
            status, reply = self.call('add', {**body, 'picked_at': picked_at})
            self.assertEqual(status, 200)
            self.assertEqual(reply['reminder']['due'], picked_at + 3600)
        before = self.stored()
        for picked_at in (NOW - op_log.KEEP - 1, NOW + 61, str(NOW), True, None):
            with self.subTest(picked_at=picked_at):
                self.assertEqual(self.call('add', {**body, 'picked_at': picked_at}),
                                 (400, {'error': 'Pick a time again.'}))
        self.assertEqual(self.stored(), before)

    def test_pick_receipt_replays_the_same_body_with_a_different_age(self):
        body = {'text': 'Call', 'pick': 'in 1 hour', 'picked_at': NOW, 'zone': 'UTC'}
        headers = {'X-Tether-Op': '12345678-1234-4321-9876-0123456789ab',
                   'X-Tether-Op-Created': str(NOW), 'X-Tether-Pick-Age': '5000'}
        first = self.call('add', body, headers=headers)
        self.assertEqual(first[0], 200)
        self.assertEqual(first[1]['reminder']['due'], NOW - 5 + 3600)
        before = self.stored()
        headers['X-Tether-Pick-Age'] = '12000'
        self.assertEqual(self.call('add', body, NOW + 60, headers=headers), first)
        self.assertEqual(self.call('add', {**body, 'picked_at': NOW + 1}, headers=headers), op_log.CONFLICT)
        self.assertEqual(self.stored(), before)

    def test_pick_queued_past_its_time_is_saved_as_sent_late(self):
        # Offline for two hours after "In 1 h": the reminder is saved and fires now, as a typed time does.
        body = {'text': 'Call', 'pick': 'in 1 hour', 'picked_at': NOW - 7200, 'created': NOW - 7200}
        headers = {'X-Tether-Op': '12345678-1234-4321-9876-0123456789ab',
                   'X-Tether-Op-Created': str(body['created']), 'X-Tether-Pick-Age': '7200000'}
        status, reply = self.call('add', body, headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(reply['reminder']['due'], NOW - 3600)
        self.assertEqual((reply['reminder']['state'], reply['reminder']['late']), ('due', True))
        # Without the op ID the add is not queued, so a passed pick is refused.
        self.assertEqual(self.call('add', {k: v for k, v in body.items() if k != 'created'},
                                   headers={'X-Tether-Pick-Age': '7200000'}),
                         (400, {'error': 'Pick a time in the future.', 'code': 'time-passed'}))

    def test_add_rejects_invalid_pick_bodies_and_age_headers(self):
        body = {'text': 'Call', 'pick': 'in 1 hour', 'picked_at': NOW}
        for fields in ({'pick': 'In 1 hour'}, {'pick': None}, {'due': NOW + 60}, {'when': 'in 2h'}):
            with self.subTest(fields=fields):
                self.assertEqual(self.call('add', {**body, **fields}), (400, {'error': 'Pick a time again.'}))
        for age in ('', '-1', '+1', '1.5', ' 1', '١', str(int(op_log.MAX_AGE * 1000) + 1), '9' * 5000):
            with self.subTest(age=age[:20]):
                self.assertEqual(self.call('add', body, headers={'X-Tether-Pick-Age': age}),
                                 (400, {'error': 'Pick a time again.'}))
        self.assertEqual(self.call('add', {**body, 'zone': 'Invalid/Zone'}),
                         (400, {'error': 'Pick a valid time zone.'}))
        self.assertFalse((self.folder / 'reminders.json').exists())

    def test_wall_time_snooze_uses_the_requested_zone_and_keeps_epoch_and_duration(self):
        made = self.add()
        when = '2026-11-19T10:00:00'
        zone = 'America/Havana'
        body = {'id': made['id'], 'occ': made['occ'], 'when': when, 'zone': zone}
        status, result = self.call('snooze', body)
        expected = datetime.fromisoformat(when).replace(tzinfo=ZoneInfo(zone)).timestamp()
        self.assertEqual(status, 200)
        self.assertEqual(result['reminder']['due'], expected)
        body.update(occ=result['reminder']['occ'], zone='Invalid/Zone')
        for extra, due in (({'until': NOW + 7200}, NOW + 7200), ({'for': 600}, NOW + 600)):
            status, result = self.call('snooze', {**body, **extra})
            self.assertEqual((status, result['reminder']['due']), (200, due))
            body['occ'] = result['reminder']['occ']

    def test_restore_requires_an_id_from_recently_deleted(self):
        _, body = self.call('add', {'text': 'Call', 'due': NOW + 60})
        record = body['reminder']
        self.call('delete', {'id': record['id']})
        self.assertEqual(self.call('restore', {'reminder': record})[0], 400)
        self.assertEqual(self.call('restore', {'id': 'R99'}),
                         (404, {'error': 'That reminder is no longer in Recently deleted.'}))
        self.assertEqual(self.call('restore', {'id': record['id']}), (200, body))

    def test_done_and_snooze_require_an_integer_occurrence(self):
        self.call('add', {'text': 'Call', 'due': NOW + 60})
        before = self.stored()
        for action, extra in (('done', {}), ('snooze', {'for': 3600})):
            for occurrence in ({}, {'occ': None}, {'occ': '1'}, {'occ': True}, {'occ': 1.0}):
                with self.subTest(action=action, occurrence=occurrence):
                    self.assertEqual(self.call(action, {'id': 'R1', **extra, **occurrence}),
                                     (400, {'error': 'Include the reminder occurrence (occ) as an integer.'}))
                    self.assertEqual(self.stored(), before)

    def test_notification_actions_reject_a_stale_occurrence(self):
        self.call('add', {'text': 'Call', 'due': NOW + 60})
        status, body = self.call('snooze', {'id': 'R1', 'occ': 1, 'for': 3600})
        record = body['reminder']
        self.assertEqual((status, record['occ'], record['due']), (200, 2, NOW + 3600))
        before = self.stored()
        for action, extra in (('done', {}), ('snooze', {'for': 3600})):
            with self.subTest(action=action):
                self.assertEqual(self.call(action, {'id': 'R1', 'occ': 1, **extra}),
                                 (409, {'error': 'This reminder changed after that notice. Open Reminders to see it.'}))
                self.assertEqual(self.stored(), before)
        status, body = self.call('done', {'id': 'R1', 'occ': 2})
        self.assertEqual((status, body['reminder']['state']), (200, 'done'))

    def test_server_wiring(self):
        source = (Path(__file__).with_name('server.py')).read_text()
        self.assertIn('elif reminders.handles(path):\n                reminders.get(self)', source)
        self.assertIn('not reminders.handles(self.path)', source)
        self.assertIn('if reminders.handles(self.path):\n                reminders.serve(self, body)', source)
        self.assertLess(source.index('ThreadingHTTPServer((host, port), Handler)'), source.index('REMINDERS.start()'))


class DeliveryTests(Base):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name)
        for patcher in (mock.patch.object(paths, 'CONFIG', self.config),
                        mock.patch.object(urgent_ping, '_REMINDERS', deque())):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.runner = mock.Mock(return_value=SimpleNamespace(returncode=0, stderr=b''))

    def mock_web_push(self, stack, sender, error=RuntimeError):
        import server
        push = server.push
        store = self.config / 'push.json'
        for patcher in (
            mock.patch.object(push, 'STORE', store),
            mock.patch.object(push, 'delivery_settings', return_value={}),
            mock.patch.object(push, 'webpush', sender),
            mock.patch.object(push, 'WebPushException', error, create=True),
            mock.patch.object(push, 'vapid_keys', return_value=('pem', None)),
            mock.patch.object(push, 'Vapid02', mock.Mock(), create=True),
        ):
            stack.enter_context(patcher)
        return {'push': server.REMINDERS.channels['push']}, store

    def remind(self, **record):
        return urgent_ping.remind(dict({'id': 'R1', 'occ': 1, 'text': 'Check usage'}, **record),
                                  clock=lambda: 1000, runner=self.runner)

    def test_ping_has_its_own_limit_link_and_no_reply_key(self):
        self.assertTrue(self.remind())  # not set up: nothing to retry
        self.runner.assert_not_called()
        (self.config / 'urgent-ping.json').write_text(json.dumps(
            {'command': ['ping', '{title}', '{question}', '{url}', '{pane}'], 'base_url': 'https://tether.example/'}))
        self.assertTrue(self.remind(late=True))
        self.assertEqual(self.runner.call_args.args[0],
                         ['ping', 'Tether: Reminder (late)', 'Check usage', 'https://tether.example/chat/?go=reminders&reminder=R1', ''])
        for _ in range(19):
            self.assertTrue(self.remind())
        self.assertFalse(self.remind())  # 21st in an hour: the tick tries again later
        (self.config / 'urgent-ping.json').write_text(json.dumps({'enabled': False, 'command': ['ping']}))
        self.assertTrue(self.remind())  # pings off: nothing to retry

    def test_ping_returns_the_command_result_and_counts_only_runs(self):
        (self.config / 'urgent-ping.json').write_text(json.dumps({'command': ['ping']}))
        self.runner.side_effect = [OSError('cannot start'), subprocess.TimeoutExpired('ping', 60),
                                   SimpleNamespace(returncode=1), SimpleNamespace(returncode=0)]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(self.remind())
            self.assertEqual(len(urgent_ping._REMINDERS), 0)
            self.assertTrue(self.remind())
            self.assertEqual(len(urgent_ping._REMINDERS), 1)
            self.assertFalse(self.remind())
            self.assertTrue(self.remind())
        self.assertEqual(len(urgent_ping._REMINDERS), 3)
        self.assertEqual(self.runner.call_count, 4)
        self.assertEqual({call.kwargs['env']['TETHER_PING_KEY'] for call in self.runner.call_args_list}, {'R1:1'})

    def test_ping_timeout_marks_occurrence_sent_with_its_key(self):
        (self.config / 'urgent-ping.json').write_text(json.dumps({'command': ['ping']}))
        rid = self.add(due=NOW + 60)['id']
        reminders.change(rid, 'snooze', {'occ': 1, 'for': 60}, now=NOW + 1)
        self.runner.side_effect = subprocess.TimeoutExpired('ping', 60)
        channels = {'ping': lambda record: urgent_ping.remind(record, clock=lambda: 1000, runner=self.runner)}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(reminders.tick(channels, now=NOW + 61), [(rid, 'ping')])
            self.assertEqual(reminders.tick(channels, now=NOW + 91), [])
        self.runner.assert_called_once()
        self.assertEqual(self.runner.call_args.kwargs['env']['TETHER_PING_KEY'], f'{rid}:2')
        self.assertEqual(err.getvalue().strip(), 'Reminder ping timed out; not retried to avoid a duplicate')
        record = self.stored()['reminders'][0]
        self.assertEqual((record['sent'], record['failed'], record['tries']), (['ping'], [], {}))

    def test_server_delivery_follows_the_urgent_setting(self):
        import server
        self.assertIs(server.REMINDERS.channels['ping'], urgent_ping.remind)
        endpoint = 'https://example.test/device'

        def send_all(_payload, _urgent, *, endpoints, on_delivered, **_):
            self.assertEqual(endpoints, {endpoint})
            on_delivered(endpoint)
            return 1

        channels = {'push': server.REMINDERS.channels['push']}
        for mode, pushes, silent in (('sound', 1, False), ('silent', 1, True), ('off', 0, None)):
            with self.subTest(mode=mode), \
                    mock.patch.object(server.push, 'delivery_settings', return_value={'urgent': mode}), \
                    mock.patch.object(server.push, 'load_strict', return_value={endpoint: {}}), \
                    mock.patch.object(server.push, 'send_all', side_effect=send_all) as send:
                rid = self.add(due=NOW + 60)['id']
                self.assertEqual(reminders.tick(channels, now=NOW + 60), [(rid, 'push')])
                self.assertEqual(send.call_count, pushes)
                if pushes:
                    self.assertEqual(send.call_args.args[0]['silent'], silent)
                    self.assertTrue(send.call_args.args[1])

    def test_done_before_push_audience_is_saved_skips_the_attempt(self):
        import server
        rid = self.add(due=NOW + 60)['id']

        def subscriptions(_store):
            reminders.change(rid, 'done', {'occ': 1}, now=NOW + 60)
            return {'https://example.test/device': {}}

        with mock.patch.object(server.push, 'delivery_settings', return_value={}), \
                mock.patch.object(server.push, 'load_strict', side_effect=subscriptions), \
                mock.patch.object(server.push, 'send_all') as send:
            channels = {'push': server.REMINDERS.channels['push']}
            self.assertEqual(reminders.tick(channels, now=NOW + 60), [])
            send.assert_not_called()
        record = self.stored()['reminders'][0]
        self.assertEqual((record['sent'], record['tries']), ([], {}))
        self.assertNotIn('push', record)

    def test_push_store_read_errors_retry_without_saving_an_audience(self):
        endpoint = 'https://example.test/device'
        started = NOW + 60
        read_text = Path.read_text
        for invalid in ('corrupt JSON', '[]', None):
            with self.subTest(invalid=invalid), contextlib.ExitStack() as stack:
                sender = mock.Mock()
                channels, store = self.mock_web_push(stack, sender)
                rid = self.add(due=started)['id']
                good = json.dumps({endpoint: {'subscription': {'endpoint': endpoint}}})
                store.write_text(invalid if invalid is not None else good)

                def read(path, *args, **kwargs):
                    if path == store and invalid is None:
                        raise PermissionError('cannot read subscriptions')
                    return read_text(path, *args, **kwargs)

                with mock.patch.object(type(store), 'read_text', read):
                    self.assertEqual(reminders.tick(channels, now=started), [])
                sender.assert_not_called()
                record = self.stored()['reminders'][-1]
                self.assertNotIn('push', record)
                self.assertEqual((record['sent'], record['retry_at']), ([], {'push': started + 30}))
                store.write_text(good)
                self.assertEqual(reminders.tick(channels, now=started + 30), [(rid, 'push')])
                sender.assert_called_once()
                self.assertEqual(sender.call_args.kwargs['subscription_info']['endpoint'], endpoint)

    def test_push_store_read_error_after_send_keeps_the_audience_for_retry(self):
        endpoint = 'https://example.test/device'
        good = json.dumps({endpoint: {'subscription': {'endpoint': endpoint}}})
        with contextlib.ExitStack() as stack:
            sender = mock.Mock()
            channels, store = self.mock_web_push(stack, sender)
            rid = self.add(due=NOW + 60)['id']
            store.write_text(good)

            def fail(**_):
                store.write_text('corrupt JSON')
                raise OSError('temporary push failure')

            sender.side_effect = fail
            self.assertEqual(reminders.tick(channels, now=NOW + 60), [])
            record = self.stored()['reminders'][0]
            self.assertEqual((record['sent'], record['tries']), ([], {'push': 1}))
            self.assertEqual(record['push'], {'audience': [reminders._push_id(endpoint)], 'to': []})
            sender.side_effect = None
            store.write_text(good)
            self.assertEqual(reminders.tick(channels, now=NOW + 90), [(rid, 'push')])
            self.assertEqual(sender.call_count, 2)

    def test_push_stops_remaining_endpoints_after_done_snooze_or_delete(self):
        import server
        first, second = 'https://example.test/first', 'https://example.test/second'
        started = NOW + 60
        send_all = server.push.send_all
        for action, body in (('done', {'occ': 1}), ('snooze', {'occ': 1, 'for': 60}), ('delete', {})):
            with self.subTest(action=action), contextlib.ExitStack() as stack:
                sender = mock.Mock()
                channels, store = self.mock_web_push(stack, sender)
                store.write_text(json.dumps({endpoint: {'subscription': {'endpoint': endpoint}}
                                             for endpoint in (first, second)}))
                rid = self.add(due=started)['id']

                def send_with_change(*args, on_delivered, **kwargs):
                    def accept_then_change(endpoint):
                        on_delivered(endpoint)
                        if endpoint == first:
                            reminders.change(rid, action, body, now=started)

                    return send_all(*args, on_delivered=accept_then_change, **kwargs)

                with mock.patch.object(server.push, 'send_all', send_with_change):
                    self.assertEqual(reminders.tick(channels, now=started), [])
                self.assertEqual([c.kwargs['subscription_info']['endpoint'] for c in sender.call_args_list], [first])
                records = self.stored()['deleted' if action == 'delete' else 'reminders']
                record = next(record for record in records if record['id'] == rid)
                self.assertEqual((record['sent'], record['tries'], record['sending']), ([], {}, {}))
                if action == 'snooze':
                    self.assertNotIn('push', record)
                    continue
                self.assertEqual(record['push']['to'], [reminders._push_id(first)])
                if action == 'done':
                    reminders.change(rid, 'reopen', now=started)
                else:
                    reminders.restore(rid, now=started)
                sender.reset_mock()
                self.assertEqual(reminders.tick(channels, now=started), [(rid, 'push')])
                sender.assert_called_once()
                self.assertEqual(sender.call_args.kwargs['subscription_info']['endpoint'], second)

    def test_web_push_lost_answer_is_not_sent_again_but_unsent_request_retries(self):
        # The push service can accept a request and then lose its answer (read timeout, peer closed the connection).
        # A retry would show the reminder twice. An error that proves the request never left must retry.
        # The errors copy how requests wraps urllib3 and http.client errors (names, nesting in args).
        import server
        request_error = type('RequestException', (OSError,), {})
        connection_error = type('ConnectionError', (request_error,), {})
        inner = lambda name: type(name, (Exception,), {})('detail')
        cases = (
            ('read timeout', type('ReadTimeout', (request_error,), {})('lost'), False),
            ('peer closed after the request', connection_error(type('ProtocolError', (Exception,), {})(
                'Connection aborted.', inner('RemoteDisconnected'))), False),
            ('connect timeout', type('ConnectTimeout', (connection_error,), {})('slow'), True),
            ('refused', connection_error(type('MaxRetryError', (Exception,), {})(inner('NewConnectionError'))), True),
        )
        started = NOW + 60
        for label, error, again in cases:
            with self.subTest(label), contextlib.ExitStack() as stack:
                sender = mock.Mock(side_effect=[error, None])
                channels, store = self.mock_web_push(stack, sender)
                endpoint = 'https://example.test/' + label.replace(' ', '-')
                store.write_text(json.dumps({endpoint: {'subscription': {'endpoint': endpoint}}}))
                rid = self.add(due=started)['id']
                stack.callback(lambda rid=rid: reminders.change(rid, 'delete'))  # the next case starts with nothing due
                self.assertEqual(reminders.tick(channels, now=started), [] if again else [(rid, 'push')])
                second = reminders.tick(channels, now=started + 3600)
                self.assertEqual(sender.call_count, 2 if again else 1)
                self.assertEqual(second, [(rid, 'push')] if again else [])
                record = next(r for r in self.stored()['reminders'] if r['id'] == rid)
                self.assertIn('push', record['sent'])
                self.assertEqual(record['push']['to'], [reminders._push_id(endpoint)])

    def test_web_push_retries_only_unreached_members_of_the_first_audience(self):
        import server

        class PushError(Exception):
            def __init__(self, status):
                self.response = SimpleNamespace(status_code=status)

        first, second, new = [f'https://example.test/{name}' for name in ('first', 'second', 'new')]

        def subscribe(*endpoints):
            push.save({endpoint: {'subscription': {'endpoint': endpoint}} for endpoint in endpoints}, store)

        def short_id(endpoint):
            return hashlib.sha256(endpoint.encode()).hexdigest()[:16]

        for outcome in ('retry', 'new device', 'unsubscribed', 'gone', 'crash'):
            with self.subTest(outcome=outcome), contextlib.ExitStack() as stack:
                rid = self.add(due=NOW + 60)['id']
                sender = mock.Mock(side_effect=[None, {
                    'gone': PushError(410), 'crash': SystemExit(),
                }.get(outcome, PushError(503))])
                channels, store = self.mock_web_push(stack, sender, error=PushError)
                push = server.push
                subscribe(first, second)
                started = NOW + 60
                if outcome == 'crash':
                    with self.assertRaises(SystemExit):
                        reminders.tick(channels, now=started)
                else:
                    initial = [(rid, 'push')] if outcome == 'gone' else []
                    self.assertEqual(reminders.tick(channels, now=started), initial)
                record = self.stored()['reminders'][-1]
                self.assertCountEqual(record['push']['audience'], [short_id(first), short_id(second)])
                self.assertEqual(record['push']['to'], [short_id(first)])
                self.assertEqual([c.kwargs['subscription_info']['endpoint'] for c in sender.call_args_list],
                                 [first, second])

                if outcome in ('crash', 'new device'):
                    subscribe(first, second, new)
                elif outcome == 'unsubscribed':
                    push.unsubscribe(second, store)
                elif outcome == 'gone':
                    self.assertNotIn(second, push.load(store))
                sender.reset_mock(side_effect=True)
                sender.return_value = None
                completed = [] if outcome == 'gone' else [(rid, 'push')]
                retry_at = started + (120 if outcome == 'crash' else 30)
                self.assertEqual(reminders.tick(channels, now=retry_at), completed)
                expected = [second] if outcome in ('retry', 'new device', 'crash') else []
                self.assertEqual([c.kwargs['subscription_info']['endpoint'] for c in sender.call_args_list], expected)
                self.assertEqual(self.stored()['reminders'][-1]['sent'], ['push'])

                if outcome == 'new device':
                    reminders.change(rid, 'snooze', {'occ': 1, 'for': 60}, now=started + 30)
                    self.assertNotIn('push', self.stored()['reminders'][-1])
                    sender.reset_mock()
                    self.assertEqual(reminders.tick(channels, now=started + 90), [(rid, 'push')])
                    self.assertEqual([c.kwargs['subscription_info']['endpoint'] for c in sender.call_args_list],
                                     [first, second, new])


class CliTests(Base):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(agent_reminder_cli.agent_backlog_cli, 'project_name', return_value='tether'), \
                mock.patch.object(agent_reminder_cli.agent_backlog_cli, 'guess_agent', return_value='claude'), \
                mock.patch.dict(os.environ, {'TMUX_PANE': '%5', 'CLAUDE_CODE_SESSION_ID': 'sess-1'}):
            code = agent_reminder_cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_add_list_snooze_done_delete(self):
        code, out, _ = self.run_cli('add', 'Fable check', '--at', '2027-11-19 10:00', '--pane', '%5', '--item', 'b224')
        self.assertEqual(code, 0)
        self.assertIn('R1  2027-11-19 10:00 IST (2027-11-19T04:30:00Z)  scheduled  Fable check', out)
        record = self.stored()['reminders'][0]
        self.assertEqual(record['link']['pane'], '%5')
        self.assertEqual((record['link']['item'], record['link']['project']), ('B224', 'tether'))
        self.assertTrue(record['by'])
        self.assertIn('R1', self.run_cli('list')[1])
        self.assertEqual(self.run_cli('snooze', 'R1', '--until', 'in 2h')[0], 0)
        self.assertIn('Done: R1', self.run_cli('done', 'r1')[1])
        self.assertEqual(self.run_cli('list')[1].strip(), 'No reminders.')
        self.assertIn('done', self.run_cli('list', '--all')[1])
        self.assertEqual(self.run_cli('delete', 'R1')[1].strip(), 'Deleted R1.')

    def test_errors_go_to_stderr(self):
        code, out, err = self.run_cli('add', 'x', '--at', '2000-01-01 10:00')
        self.assertEqual((code, out), (1, ''))
        self.assertIn('Pick a time in the future', err)
        self.assertEqual(self.run_cli('done', 'R9')[0], 1)
        self.assertEqual(self.run_cli('add', 'x', '--at', 'soon')[0], 1)

    def test_invalid_clock_values_and_dates_report_a_cli_error(self):
        for when in ('tomorrow 25:00', '23:60', '2026-13-01 10:00', 'tomorrow 10:99', '24:15', '2027-02-29 10:00'):
            with self.subTest(when=when):
                code, out, err = self.run_cli('add', 'x', '--at', when)
                self.assertEqual((code, out), (1, ''))
                self.assertIn('Cannot read the time', err)

    def test_no_project(self):
        self.run_cli('add', 'x', '--at', 'in 1h', '--no-project')
        self.assertIsNone(self.stored()['reminders'][0]['link'])

    def test_calendar_repeat_options(self):
        with mock.patch.object(reminders.time, 'time', return_value=NOW):
            for flags, label in ((('--interval', '3'), 'every 3 months (day 31)'),
                                 (('--last-day',), 'every month (last day)'),
                                 (('--interval', '3', '--last-day'), 'every 3 months (last day)')):
                with self.subTest(flags=flags):
                    code, out, err = self.run_cli('add', 'x', '--at', '2027-01-31', '--every', 'month', *flags)
                    self.assertEqual((code, err), (0, ''))
                    self.assertIn(f' scheduled  {label}  x', out)

    def test_invalid_repeat_combinations_report_a_cli_error(self):
        for flags in (('--every', 'week', '--last-day'), ('--last-day',), ('--interval', '2'),
                      ('--every', 'weekday', '--interval', '2'), ('--every', 'month', '--interval', '0')):
            with self.subTest(flags=flags):
                code, out, err = self.run_cli('add', 'x', '--at', 'in 1h', *flags)
                self.assertEqual((code, out), (1, ''))
                self.assertIn('Reminder error: ', err)
        self.assertFalse((self.folder / 'reminders.json').exists())

    def test_shown_formats_repeat_rules(self):
        anchor = reminders.parse_when('2026-11-19 10:00', now=NOW)
        for fields, label in (
            ({'every': 'day'}, 'day'), ({'every': 'day', 'interval': 3}, '3 days'),
            ({'every': 'weekday'}, 'weekday'), ({'every': 'week'}, 'week (Thu)'),
            ({'every': 'week', 'interval': 2}, '2 weeks (Thu)'),
            ({'every': 'month', 'day': 31}, 'month (day 31)'), ({'every': 'month', 'day': -1}, 'month (last day)'),
            ({'every': 'month', 'interval': 3, 'day': 5}, '3 months (day 5)'),
            ({'every': 'year', 'month': 2, 'day': 29}, 'year (29 Feb)'),
            ({'every': 'year', 'interval': 2, 'month': 11, 'day': 21}, '2 years (21 Nov)'),
        ):
            with self.subTest(fields=fields):
                rule = {'zone': tether_zone.name(), 'anchor': anchor, **fields}
                record = {'id': 'R1', 'text': 'x', 'due': anchor, 'state': 'scheduled', 'repeat': rule}
                self.assertTrue(agent_reminder_cli.shown(record).endswith(f'  every {label}  x'))


class RepeatTests(Base):
    @staticmethod
    def ist(day, hour=10, minute=0):
        return datetime(2026, 11, day, hour, minute, tzinfo=ZoneInfo('Asia/Kolkata')).timestamp()

    def complete(self, item, now):
        return reminders.change(item['id'], 'done', {'occ': item['occ']}, now=now)

    def following(self, done, now):
        return next(item for item in reminders.listing(now=now)['reminders'] if item['id'] == done['next_id'])

    def test_daily_done_before_due_moves_the_rule_to_a_fresh_copy(self):
        anchor = self.ist(19)
        link = {'pane': '%5', 'item': 'B227'}
        item = self.add('Read the report', due=anchor, by='codex', link=link, repeat='day')
        self.assertEqual(item['repeat'], {'every': 'day', 'anchor': anchor, 'zone': 'Asia/Kolkata'})
        self.assertIsNone(item['next_id'])
        now = self.ist(19, 9)
        done = self.complete(item, now)
        upcoming = self.following(done, now)
        self.assertEqual((done['state'], done['repeat'], done['next_id']), ('done', None, 'R2'))
        self.assertNotEqual(item['id'], upcoming['id'])
        self.assertEqual((upcoming['text'], upcoming['link'], upcoming['by']), (item['text'], link, 'codex'))
        self.assertEqual((upcoming['created'], upcoming['due']), (now, self.ist(20)))
        self.assertEqual(upcoming['repeat'], {**item['repeat'], 'anchor': self.ist(20), 'origin': anchor})
        self.assertEqual((upcoming['state'], upcoming['occ'], upcoming['snoozes']), ('scheduled', 1, 0))

    def test_weekday_moves_from_friday_to_monday(self):
        item = self.add(due=self.ist(20), repeat='weekday')
        self.assertEqual(self.following(self.complete(item, self.ist(20)), self.ist(20))['due'], self.ist(23))

    def test_weekly_moves_to_the_same_weekday(self):
        item = self.add(due=self.ist(19), repeat='week')
        self.assertEqual(self.following(self.complete(item, self.ist(19)), self.ist(19))['due'], self.ist(26))

    def test_monthly_clamps_and_recovers_the_original_day(self):
        for day, dates in ((31, ('2027-02-28', '2027-03-31', '2027-04-30')),
                           (30, ('2027-02-28', '2027-03-30'))):
            with self.subTest(day=day):
                due = reminders.parse_when(f'2027-01-{day}', now=NOW)
                item = self.add(due=due, repeat='month')
                for date in dates:
                    now = item['due']
                    item = self.following(self.complete(item, now), now)
                    self.assertEqual((item['due'], item['repeat']['day']),
                                     (reminders.parse_when(date, now=NOW), day))

    def test_monthly_last_day(self):
        due = reminders.parse_when('2026-11-30', now=NOW)
        item = self.add(due=due, repeat={'every': 'month', 'last_day': True})
        for date in ('2026-12-31', '2027-01-31', '2027-02-28'):
            now = item['due']
            item = self.following(self.complete(item, now), now)
            self.assertEqual((item['due'], item['repeat']['day']), (reminders.parse_when(date, now=NOW), -1))

    def test_yearly_leap_day_returns_in_leap_years(self):
        due = reminders.parse_when('2028-02-29', now=NOW)
        rule = self.add(due=due, repeat='year')['repeat']
        self.assertEqual((rule['day'], rule['month']), (29, 2))
        for year, day in ((2029, 28), (2030, 28), (2031, 28), (2032, 29)):
            due = reminders.next_due(rule, rule['anchor'])
            self.assertEqual(due, reminders.parse_when(f'{year}-02-{day}', now=NOW))
            rule = dict(rule, anchor=due)

    def test_late_done_keeps_the_interval_phase(self):
        for every, interval, start, late, expected in (
            ('day', 3, '2027-01-01', '2027-01-10', '2027-01-13'),
            ('week', 2, '2026-11-19', '2027-01-10', '2027-01-14'),
            ('month', 3, '2027-01-31', '2027-11-01', '2028-01-31'),
            ('year', 2, '2028-02-29', '2034-03-01', '2036-02-29'),
        ):
            with self.subTest(every=every):
                due = reminders.parse_when(start, now=NOW)
                now = reminders.parse_when(late, now=NOW)
                item = self.add(due=due, repeat={'every': every, 'interval': interval})
                upcoming = self.following(self.complete(item, now), now)
                self.assertEqual((upcoming['due'], upcoming['repeat']['interval']),
                                 (reminders.parse_when(expected, now=NOW), interval))

    def test_monthly_rolls_over_the_year(self):
        for start, interval, expected in (('2026-12-15', 1, '2027-01-15'), ('2026-11-25', 5, '2027-04-25')):
            with self.subTest(interval=interval):
                due = reminders.parse_when(start, now=NOW)
                item = self.add(due=due, repeat={'every': 'month', 'interval': interval})
                upcoming = self.following(self.complete(item, due), due)
                self.assertEqual(upcoming['due'], reminders.parse_when(expected, now=NOW))

    def test_weekday_keeps_a_saturday_first_due(self):
        anchor = self.ist(21)
        item = self.add(due=anchor, repeat='weekday')
        sent = []
        reminders.tick({'push': lambda item: sent.append(item['due']) or True}, now=anchor)
        self.assertEqual(sent, [anchor])
        done = self.complete(item, anchor)
        upcoming = self.following(done, anchor)
        self.assertEqual(upcoming['due'], self.ist(23))
        stored = next(record for record in self.stored()['reminders'] if record['id'] == upcoming['id'])
        self.assertEqual([stored[key] for key in ('sent', 'tries', 'retry_at', 'sending', 'failed', 'fired_at', 'late')],
                         [[], {}, {}, {}, [], None, False])

    def test_catch_up_creates_only_one_strictly_future_copy(self):
        anchor = self.ist(9)
        item = reminders.add('Late report', anchor, now=self.ist(8), repeat='day')
        now = self.ist(19)
        count = len(reminders.listing(now=now)['reminders'])
        done = self.complete(item, now)
        self.assertEqual(len(reminders.listing(now=now)['reminders']), count + 1)
        self.assertEqual(self.following(done, now)['due'], self.ist(20))
        weekly = reminders.add('Old weekly report', anchor, now=self.ist(8), repeat='week')
        self.assertEqual(self.following(self.complete(weekly, now), now)['due'], self.ist(23))

    def test_snooze_keeps_the_anchor_for_short_and_long_snoozes(self):
        anchor = self.ist(19)
        for day, next_day in ((19, 20), (21, 22)):
            with self.subTest(day=day):
                item = self.add(due=anchor, repeat='day')
                until, now = self.ist(day, 18), self.ist(day, 18, 5)
                snoozed = reminders.change(item['id'], 'snooze', {'occ': item['occ'], 'until': until}, now=anchor)
                self.assertEqual((snoozed['due'], snoozed['repeat']['anchor']), (until, anchor))
                self.assertEqual(self.following(self.complete(snoozed, now), now)['due'], self.ist(next_day))

    def test_done_is_idempotent_and_reopened_copy_is_one_off(self):
        item = self.add(due=self.ist(19), repeat='day')
        now = self.ist(19, 9)
        done = self.complete(item, now)
        stored = self.stored()
        self.assertEqual(self.complete(item, now + 1), done)
        self.assertEqual(self.stored(), stored)
        reopened = reminders.change(item['id'], 'reopen', now=now + 2)
        self.assertIsNone(reopened['repeat'])
        self.complete(reopened, now + 3)
        self.assertEqual(len(self.stored()['reminders']), 2)

    def test_delete_and_restore_preserve_the_open_rule(self):
        item = self.add(due=self.ist(19), repeat='day')
        now = self.ist(19)
        reminders.change(item['id'], 'delete', now=now)
        listed = reminders.listing(now=now)
        self.assertEqual(listed['reminders'], [])
        self.assertEqual(listed['deleted'][0]['repeat'], item['repeat'])
        self.assertEqual(reminders.restore(item['id'], now=now), item)
        done = self.complete(item, now)
        reminders.change(done['id'], 'delete', now=now)
        self.assertEqual(self.following(done, now)['due'], self.ist(20))

    def test_rule_only_edit_keeps_schedule_and_delivery_state(self):
        anchor = self.ist(19)
        item = self.add(due=anchor, repeat='day')
        snoozed = reminders.change(item['id'], 'snooze', {'occ': 1, 'for': 3600}, now=anchor)
        reminders.tick({'push': lambda _: False, 'ping': lambda _: True}, now=snoozed['due'])
        before = self.stored()['reminders'][0]
        edited = reminders.change(item['id'], 'edit', {'repeat': 'week'}, now=snoozed['due'])
        rule = {'every': 'week', 'anchor': anchor, 'zone': 'Asia/Kolkata'}
        self.assertEqual(edited['repeat'], rule)
        self.assertEqual(self.stored()['reminders'][0], {**before, 'repeat': rule})

    def test_edit_due_reanchors_and_stop_repeating_creates_no_copy(self):
        item = self.add(due=self.ist(19))
        rid = item['id']
        edited = reminders.change(rid, 'edit', {'repeat': 'day'}, now=NOW)
        self.assertEqual(edited['repeat']['anchor'], self.ist(19))
        edited = reminders.change(rid, 'edit', {'due': self.ist(20)}, now=NOW)
        self.assertEqual(edited['repeat']['anchor'], self.ist(20))
        edited = reminders.change(rid, 'edit', {'due': self.ist(21), 'repeat': 'weekday'}, now=NOW)
        self.assertEqual(edited['repeat'], {'every': 'weekday', 'anchor': self.ist(21), 'zone': 'Asia/Kolkata'})
        stopped = reminders.change(rid, 'edit', {'repeat': None}, now=NOW)
        self.assertIsNone(stopped['repeat'])
        self.assertIsNone(self.complete(stopped, NOW)['next_id'])
        self.assertEqual(len(self.stored()['reminders']), 1)

    def test_rule_only_calendar_edits_use_the_anchor_and_keep_the_original_day(self):
        jan = reminders.parse_when('2027-01-31', now=NOW)
        feb = reminders.parse_when('2027-02-28', now=NOW)
        item = self.add(due=jan, repeat='day')
        snoozed = reminders.change(item['id'], 'snooze', {'occ': 1, 'until': feb}, now=jan)
        edited = reminders.change(snoozed['id'], 'edit', {'repeat': 'month'}, now=jan)
        self.assertEqual((edited['due'], edited['repeat']['anchor'], edited['repeat']['day']), (feb, jan, 31))
        clamped = self.following(self.complete(edited, jan), jan)
        self.assertEqual(clamped['due'], feb)
        rule = {'every': 'month', 'interval': 2}
        edited = reminders.change(clamped['id'], 'edit', {'repeat': rule}, now=jan)
        self.assertEqual(edited['repeat']['day'], 31)
        upcoming = self.following(self.complete(edited, feb), feb)
        self.assertEqual(upcoming['due'], reminders.parse_when('2027-04-30', now=NOW))
        last = reminders.change(upcoming['id'], 'edit', {'repeat': {**rule, 'last_day': True}}, now=feb)
        self.assertEqual(last['repeat']['day'], -1)
        edited = reminders.change(last['id'], 'edit', {'repeat': rule}, now=feb)
        self.assertEqual(edited['repeat']['day'], 30)

    def test_due_edit_rederives_the_calendar_fields(self):
        jan = reminders.parse_when('2027-01-31', now=NOW)
        mar = reminders.parse_when('2027-03-12 14:00', now=NOW)
        for every in ('month', 'year'):
            for include_rule in (False, True):
                with self.subTest(every=every, include_rule=include_rule):
                    item = self.add(due=jan, repeat=every)
                    item = self.following(self.complete(item, jan), jan)
                    body = {'due': mar, **({'repeat': every} if include_rule else {})}
                    edited = reminders.change(item['id'], 'edit', body, now=jan)
                    expected = {'every': every, 'day': 12, 'anchor': mar, 'zone': tether_zone.name()}
                    if every == 'year':
                        expected['month'] = 3
                    self.assertEqual(edited['repeat'], expected)

    def test_repeat_edits_on_done_and_bad_rules_are_rejected(self):
        for rule in ('hour', 'never', True, []):
            with self.subTest(rule=rule):
                with self.assertRaises(reminders.ReminderError) as error:
                    self.add(repeat=rule)
                self.assertEqual((error.exception.status, str(error.exception)),
                                 (400, 'Pick a repeat: never, day, weekday, week, month or year.'))
        item = self.add()
        with self.assertRaises(reminders.ReminderError) as error:
            reminders.change(item['id'], 'edit', {'repeat': 'hour'}, now=NOW)
        self.assertEqual(error.exception.status, 400)
        self.complete(item, NOW)
        for rule in ('day', None):
            with self.subTest(rule=rule):
                with self.assertRaises(reminders.ReminderError) as error:
                    reminders.change(item['id'], 'edit', {'repeat': rule}, now=NOW)
                self.assertEqual((error.exception.status, str(error.exception)),
                                 (409, 'That reminder is done. Reopen it first.'))

    def test_bad_repeat_objects_are_rejected_on_add_and_edit(self):
        item = self.add()
        before = self.stored()
        for rule in ({'every': 'weekday', 'interval': 2}, {'every': 'day', 'interval': 0},
                     {'every': 'day', 'interval': True}, {'every': 'day', 'interval': 1.0},
                     {'every': 'week', 'interval': 53}, {'every': 'month', 'interval': 61},
                     {'every': 'year', 'interval': 6}, {'every': 'day', 'interval': 366},
                     {'every': 'week', 'last_day': True}, {'every': 'year', 'last_day': True},
                     {'every': 'month', 'last_day': 'true'}, {'every': 'month', 'last_day': 1},
                     {'every': 'month', 'day': 31}, {'every': 'year', 'month': 11},
                     {'every': 'hour'}, {'every': []}, {}):
            with self.subTest(rule=rule):
                with self.assertRaises(reminders.ReminderError) as added:
                    self.add(repeat=rule)
                with self.assertRaises(reminders.ReminderError) as edited:
                    reminders.change(item['id'], 'edit', {'repeat': rule}, now=NOW)
                self.assertEqual((added.exception.status, edited.exception.status), (400, 400))
                self.assertEqual(str(added.exception), str(edited.exception))
                self.assertEqual(self.stored(), before)

    def test_repeat_interval_limits_and_default_storage(self):
        for every, interval in (('day', 365), ('weekday', 1), ('week', 52), ('month', 60), ('year', 5)):
            with self.subTest(every=every):
                self.assertNotIn('interval', self.add(repeat={'every': every, 'interval': 1})['repeat'])
                rule = self.add(repeat={'every': every, 'interval': interval})['repeat']
                self.assertEqual(rule.get('interval', 1), interval)

    def test_load_validates_stored_calendar_fields_and_intervals(self):
        item = self.add(repeat='day')
        stored = self.stored()
        legacy = item['repeat']
        month = dict(legacy, every='month', day=30)
        year = dict(month, every='year', month=11)
        bad = (dict(legacy, interval=True), dict(legacy, every='weekday', interval=2),
               dict(month, interval=61), dict(month, day=0), dict(month, day=32), dict(month, day=True),
               dict(year, month=13), dict(year, month=False), dict(year, month=None),
               dict(legacy, every='month'), dict(month, every='year'),
               dict(month, anchor=1e20), dict(legacy, anchor=-1e20), dict(year, anchor=float('nan')))
        good = (legacy, dict(month, day=-1, interval=3), year)
        # A bad origin is dropped and the rule stays: the wall time then comes from the anchor.
        stored['reminders'] = [dict(stored['reminders'][0], id=f'R{i}', repeat=repeat)
                               for i, repeat in enumerate(bad + good + (dict(month, origin='tomorrow'), dict(month, origin=1e20)), 1)]
        (self.folder / 'reminders.json').write_text(json.dumps(stored))
        self.assertEqual([r['repeat'] for r in reminders.listing(NOW)['reminders']], [None] * len(bad) + list(good) + [month, month])

    def test_v1_upgrade_keeps_all_fields_and_clears_invalid_rules(self):
        self.folder.mkdir()
        source = self.folder / 'reminders.json'
        full = {
            'id': 'R2', 'text': 'Keep delivery state', 'due': self.ist(19), 'created': NOW - 600, 'by': 'claude',
            'state': 'due', 'fired_at': NOW, 'late': True, 'snoozes': 2, 'done_at': None, 'link': {'pane': '%5'},
            'occ': 3, 'sent': ['ping'], 'tries': {'push': 2}, 'retry_at': {'push': NOW + 60},
            'sending': {'push': {'until': NOW + 120}}, 'failed': ['ping'],
            'push': {'audience': ['a', 'b'], 'to': ['a']},
        }
        records = [dict(full, id='R1', text='Keep this too'), full]
        deleted = [dict(full, id='R3', deleted_at=NOW)]
        source.write_text(json.dumps({'version': 1, 'next': 4, 'reminders': records, 'deleted': deleted}))
        listed = reminders.listing(now=NOW)
        private = {'sent', 'tries', 'retry_at', 'sending', 'push'}
        for stored, item in zip(records + deleted, listed['reminders'] + listed['deleted'], strict=True):
            self.assertEqual(item, {key: value for key, value in stored.items() if key not in private}
                             | {'repeat': None, 'next_id': None})
        self.add()
        saved = self.stored()
        self.assertEqual((saved['version'], saved['next']), (2, 5))
        for original, migrated in zip(records + deleted, saved['reminders'][:2] + saved['deleted'], strict=True):
            self.assertIsNone(migrated.pop('repeat'))
            self.assertEqual(json.dumps(migrated), json.dumps(original))

        valid = {'every': 'day', 'anchor': self.ist(19), 'zone': 'Asia/Kolkata'}
        rules = [{'every': 'month'}, 'day', {**valid, 'anchor': True}, {**valid, 'anchor': float('inf')},
                 {**valid, 'anchor': float('nan')}, {**valid, 'zone': 5}]
        saved['reminders'] = [dict(full, id=f'R{i}', repeat=rule) for i, rule in enumerate(rules, 10)]
        source.write_text(json.dumps(saved))
        self.assertEqual([item['repeat'] for item in reminders.listing(now=NOW)['reminders']], [None] * len(rules))

    def test_wall_clock_survives_dst(self):
        zone = ZoneInfo('America/New_York')
        prefs_sync.save({'timeZone': zone.key})
        anchor = datetime(2026, 10, 31, 10, tzinfo=zone).timestamp()
        expected = datetime(2026, 11, 1, 10, tzinfo=zone).timestamp()
        item = reminders.add('Across DST', anchor, now=anchor - 3600, repeat='day')
        self.assertEqual(item['repeat']['zone'], zone.key)
        self.assertEqual(self.following(self.complete(item, anchor), anchor)['due'], expected)
        self.assertEqual(expected - anchor, 25 * 3600)

    def test_new_parses_follow_a_preference_change_without_restart(self):
        now = datetime(2026, 11, 19, 1, tzinfo=timezone.utc).timestamp()
        for zone, expected in (('America/New_York', datetime(2026, 11, 19, 15, tzinfo=timezone.utc)),
                               ('Pacific/Auckland', datetime(2026, 11, 19, 21, tzinfo=timezone.utc))):
            with self.subTest(zone=zone):
                prefs_sync.save({'timeZone': zone})
                due = reminders.parse_when('tomorrow 10:00', now=now)
                self.assertEqual(due, expected.timestamp())
                self.assertEqual(reminders.when_text(due, now=now), 'tomorrow 10:00')

    def test_monthly_wall_clock_survives_dst(self):
        zone = ZoneInfo('America/New_York')
        anchor = datetime(2027, 2, 14, 9, tzinfo=zone).timestamp()
        expected = datetime(2027, 3, 14, 9, tzinfo=zone).timestamp()
        with mock.patch.object(tether_zone, 'name', return_value=zone.key):
            item = self.add(due=anchor, repeat='month')
        self.assertEqual(self.following(self.complete(item, anchor), anchor)['due'], expected)

    def test_rule_only_edit_keeps_the_series_zone(self):
        # A New York series edited while the server default is Kolkata keeps New York's day and wall time.
        zone = ZoneInfo('America/New_York')
        feb = datetime(2027, 2, 14, 15, tzinfo=zone).timestamp()
        with mock.patch.object(tether_zone, 'name', return_value=zone.key):
            item = self.add(due=feb, repeat='month')
        for repeat in ({'every': 'month', 'interval': 2}, {'every': 'year'}):
            with self.subTest(repeat=repeat):
                edited = reminders.change(item['id'], 'edit', {'repeat': repeat}, now=feb - 60)
                self.assertEqual((edited['repeat']['zone'], edited['repeat']['day']), ('America/New_York', 14))
        edited = reminders.change(item['id'], 'edit', {'repeat': {'every': 'month', 'interval': 2}}, now=feb - 60)
        self.assertEqual(self.following(self.complete(edited, feb), feb)['due'],
                         datetime(2027, 4, 14, 15, tzinfo=zone).timestamp())

    def test_due_edit_moves_the_series_to_the_server_zone(self):
        # A new time is typed in the server zone (IST). Due-only and due-plus-rule edits store the same day and zone.
        zone = ZoneInfo('America/New_York')
        feb = datetime(2027, 2, 14, 15, tzinfo=zone).timestamp()
        mar15 = datetime(2027, 3, 15, 1, 30, tzinfo=tether_zone.zone()).timestamp()  # still 14 Mar in New York
        for body in ({'due': mar15}, {'due': mar15, 'repeat': {'every': 'month', 'interval': 2}}):
            with self.subTest(body=body):
                with mock.patch.object(tether_zone, 'name', return_value=zone.key):
                    item = self.add(due=feb, repeat='month')
                edited = reminders.change(item['id'], 'edit', body, now=feb - 60)
                self.assertEqual((edited['repeat']['zone'], edited['repeat']['day']), (tether_zone.name(), 15))

    def test_wall_clock_survives_a_skipped_hour(self):
        zone = ZoneInfo('America/New_York')
        at = lambda day, hour=2: datetime(2026, 3, day, hour, 30, tzinfo=zone).timestamp()
        for every, first, gap, after in (('day', 7, 8, 9), ('week', 1, 8, 15)):
            with self.subTest(every=every), mock.patch.object(tether_zone, 'name', return_value=zone.key):
                item = reminders.add('Across spring-forward', at(first), now=at(first) - 3600, repeat=every)
                shifted = self.following(self.complete(item, at(first)), at(first))
                self.assertEqual(shifted['due'], at(gap, 3))
                # A rule edit on the moved copy keeps the series wall time.
                shifted = reminders.change(shifted['id'], 'edit', {'repeat': every}, now=at(first))
                self.assertEqual(self.following(self.complete(shifted, at(gap, 4)), at(gap, 4))['due'], at(after))

    def test_unknown_stored_zone_falls_back_to_default(self):
        anchor = self.ist(19)
        item = self.add(due=anchor, repeat='day')
        stored = self.stored()
        stored['reminders'][0]['repeat']['zone'] = 'Unknown/Zone'
        (self.folder / 'reminders.json').write_text(json.dumps(stored))
        self.assertEqual(self.following(self.complete(item, anchor), anchor)['due'], self.ist(20))

    def test_http_add_and_edit_round_trip(self):
        anchor = self.ist(19)

        def call(action, body):
            handler = Handler(f'{reminders.PREFIX}/{action}')
            reminders.serve(handler, body)
            status, data = handler.sent
            self.assertEqual(status, 200)
            return data['reminder']

        with mock.patch.object(reminders.time, 'time', return_value=NOW):
            item = call('add', {'text': 'Read the report', 'due': anchor, 'repeat': 'weekday'})
            self.assertEqual(item['repeat'], {'every': 'weekday', 'anchor': anchor, 'zone': 'Asia/Kolkata'})
            item = call('edit', {'id': item['id'], 'repeat': 'week'})
            self.assertEqual(item['repeat'], {'every': 'week', 'anchor': anchor, 'zone': 'Asia/Kolkata'})
            self.assertIsNone(call('edit', {'id': item['id'], 'repeat': None})['repeat'])

    def test_cli_add_list_and_done_show_the_rule(self):
        def run(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(agent_reminder_cli.main(argv), 0)
            return out.getvalue()

        with mock.patch.object(reminders.time, 'time', return_value=NOW), \
                mock.patch.object(agent_reminder_cli.agent_backlog_cli, 'guess_agent', return_value='claude'):
            run('add', 'Read the report', '--at', '2026-11-19 10:00', '--every', 'weekday', '--no-project')
            self.assertEqual(self.stored()['reminders'][0]['repeat']['every'], 'weekday')
            self.assertIn('scheduled  every weekday  Read the report', run('list'))
            self.assertIn('Next: R2  2026-11-20 10:00 IST', run('done', 'R1'))
            self.assertIn('Next: R2  2026-11-20 10:00 IST', run('done', 'R1'))
            self.assertEqual(len(self.stored()['reminders']), 2)
            run('add', 'Weekly report', '--at', '2026-11-19 10:00', '--every', 'week', '--no-project')
            self.assertIn('scheduled  every week (Thu)  Weekly report', run('list'))


if __name__ == '__main__':
    unittest.main()
