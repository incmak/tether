import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime, timezone
import hashlib
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import attention
import lessons
import prefs_sync
import tether_zone


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def entry(pane='%1', thread='t1', agent='claude', **extra):
    return dict(id=pane, thread=thread, agent=agent, **extra)


APPROVAL = {'state': 'Approval', 'approval': {'text': 'Bash command\nRun the migration?'}}


class FakeLog:
    def __init__(self, clock):
        self.clock, self.entries, self.fail = clock, [], set()
        self.record = mock.Mock(side_effect=self._record)
        self.query = mock.Mock(side_effect=self._query)
        self.capture_actor = mock.Mock(return_value={'source': 'web', 'device': 'Test browser'})

    def _record(self, kind, summary, *, actor=None, **detail):
        if kind in self.fail:
            return None
        row = dict(kind=kind, summary=summary, actor=actor, detail=detail,
                   id=f'{len(self.entries):04d}', at=self.clock())
        self.entries.append(row)
        return row

    def _query(self, *, kinds, since, limit, before=None, text=None):
        rows = [row for row in self.entries if (row['kind'] in kinds or attention.audit.KINDS[row['kind']] in kinds)
                and row['at'] >= since and (before is None or row['id'] < before)
                and (text is None or text in json.dumps(row))]
        rows.sort(key=lambda row: (row['at'], row['id']), reverse=True)
        return {'entries': rows[:limit], 'next': rows[limit - 1]['id'] if len(rows) > limit else None}


class World:
    """Fake panes with transcripts and a separate live marker for each turn end."""

    def __init__(self, store):
        self.store, self.status, self.reply, self.turn_ids, self.finished = store, {}, {}, {}, {}

    def turn(self, pane, reply, at, *, turn_id=...):
        self.status[pane], self.reply[pane], self.finished[pane] = {'state': 'Idle'}, reply, at
        self.turn_ids[pane] = f'{pane}:{at}' if turn_id is ... else turn_id

    def observe(self, *entries, **options):
        return self.store.observe(entries, lambda e: self.status.get(e['id'], {'state': 'Working'}),
                                  lambda e: (self.reply.get(e['id']), self.turn_ids.get(e['id'])),
                                  lambda e: self.finished.get(e['id']), **options)


class AttentionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / 'attention.json'
        self.review = self.enterContext(mock.patch.object(lessons, 'review', return_value={'due': False}))
        self.clock = Clock()
        self.on_urgent = mock.Mock()
        self.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.world = World(self.store)

    def tearDown(self):
        self.dir.cleanup()

    def test_canary_does_not_start_a_needs_you_row(self):
        self.world.status.update({'%1': APPROVAL, '%2': APPROVAL})
        self.world.observe(entry(canary=True), entry('%2', 't2'))
        self.assertIsNone(self.store.ask('%1', 't1'))
        self.assertIsNotNone(self.store.ask('%2', 't2'))

    def test_full_ask_shape_reads_the_next_and_urgent_lines(self):
        head = 'Done.\n\nNext: run the tests first.\n\nWhat I need from you:\n1. Hand off B491?\n   A. Allow (recommended)\n'
        for closing in ('Next: hand off B491? Reply 1A.', '2. Next: hand off B491? Reply 1A.',
                        '2) **Next:** hand off B491? Reply 1A.'):
            with self.subTest(closing=closing):
                reply = f'{head}{closing}\n\nNeeds you: yes'
                self.assertEqual(attention.reply_ask(reply), ('yes', 'hand off B491? Reply 1A.'))
                self.assertIsNone(attention.call_text(reply))
                urgent = f'{head}{closing}\nUrgent: deploy is blocked\nNeeds you: yes'
                self.assertEqual(attention.reply_ask(urgent), ('yes', 'hand off B491? Reply 1A.'))
                self.assertEqual(attention.call_text(urgent), 'deploy is blocked')
        self.assertEqual(attention.call_text(f'{head}3. Urgent: deploy is blocked\nNeeds you: yes'), 'deploy is blocked')

    def test_reply_needs_you_yes_starts_an_ask_with_the_next_line(self):
        self.world.turn('%1', 'Built it.\n\nNext: **approve** the deploy to staging.\n\nNeeds you: yes', 10)
        self.world.observe(entry())
        ask = self.store.ask('%1', 't1')
        self.assertEqual(ask['kind'], 'reply')
        self.assertEqual(ask['next'], 'approve the deploy to staging.')
        self.assertEqual(ask['since'], self.clock.now)
        self.assertFalse(ask['opened'])
        self.assertIsNone(ask['snoozed_until'])
        self.assertNotIn('reply', ask)
        self.assertFalse(ask['urgent'])

    def test_call_snooze_duration_and_default_snooze(self):
        self.world.turn('%1', 'Next: Confirm the change.\nNeeds you: yes', 10)
        self.world.observe(entry())
        ask_id = self.store.ask('%1', 't1')['id']
        for seconds in (60, 7200, None):
            with self.subTest(seconds=seconds):
                updated = self.store.act('%1', 't1', 'snooze', ask_id=ask_id, seconds=seconds)
                self.assertEqual(updated['snoozed_until'], self.clock.now + (seconds or attention.SNOOZE))
        for seconds in (False, 59, 86401, '60', float('nan')):
            with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                self.store.act('%1', 't1', 'snooze', ask_id=ask_id, seconds=seconds)
        self.assertEqual(self.store.ask('%1', 't1')['snoozed_until'], self.clock.now + attention.SNOOZE)

    def test_clear_with_ask_id_preserves_the_replacement(self):
        self.store.note_reply('%1', 't1', 'Needs you: yes', 'turn1')
        first = self.store.ask('%1', 't1')['id']
        self.store.note_reply('%1', 't1', 'Urgent: Confirm this.\nNeeds you: yes', 'turn2')
        current = self.store.ask('%1', 't1')['id']
        self.assertNotEqual(first, current)
        self.assertFalse(self.store.clear('%1', 't1', ask_id=first))
        self.assertEqual(self.store.ask('%1', 't1')['id'], current)
        self.assertTrue(self.store.clear('%1', 't1', ask_id=current))
        self.assertIsNone(self.store.ask('%1', 't1'))

    def test_holding_checks_ask_identity_with_the_state_lock_held(self):
        self.store.note_reply('%1', 't1', 'Pick a plan.\nNeeds you: yes', 'turn1')
        ask_id = self.store.ask('%1', 't1')['id']
        for action in (None, 'snooze', 'later'):
            with self.subTest(action=action):
                if action:
                    self.store.act('%1', 't1', action, ask_id=ask_id)
                with self.store.holding('%1', 't1', ask_id) as current:
                    self.assertIs(current, True)
                    self.assertTrue(self.store.lock.locked())
                self.assertFalse(self.store.lock.locked())
                # A due ask is out of Later and not snoozed.
                with self.store.holding('%1', 't1', ask_id, due=True) as current:
                    self.assertIs(current, action is None)
                    self.assertTrue(self.store.lock.locked())
                self.assertFalse(self.store.lock.locked())

        for pane, thread, identity in (('%1', 't1', 'older'), ('%1', 't2', ask_id), ('%2', 't1', ask_id)):
            with self.subTest(pane=pane, thread=thread, identity=identity):
                with self.store.holding(pane, thread, identity) as current:
                    self.assertIs(current, False)
                    self.assertTrue(self.store.lock.locked())
                self.assertFalse(self.store.lock.locked())

    def test_holding_releases_lock_when_body_raises(self):
        self.store.note_reply('%1', None, 'Pick a plan.\nNeeds you: yes', 'turn1')
        ask_id = self.store.ask('%1')['id']
        with self.assertRaisesRegex(RuntimeError, 'Paste failed'):
            with self.store.holding('%1', '', ask_id) as current:
                self.assertIs(current, True)
                self.assertTrue(self.store.lock.locked())
                raise RuntimeError('Paste failed')
        self.assertFalse(self.store.lock.locked())

    def test_urgent_text_uses_last_matching_line_and_strips_markdown(self):
        for prefix in ('Urgent:', '**Urgent:**', '- **URGENT:**', '• Urgent:', '> **urgent:**', '`Urgent:`'):
            with self.subTest(prefix=prefix):
                self.assertEqual(attention.urgent_text(f'Urgent: old\n{prefix} **Choose** `now`?\nNeeds you: yes'),
                                 'Choose now?')
        for text in (None, '', 'No urgent ask.', 'Urgent:', 'An Urgent: aside'):
            self.assertIsNone(attention.urgent_text(text))
        self.assertEqual(attention.urgent_text('Urgent: ' + 'x' * 200), 'x' * (attention.LIMIT - 1) + '…')

    def test_not_checked_text_reads_the_line_or_the_list_below_it(self):
        for prefix in ('Not checked:', '**Not checked:**', '**Not checked**:', '- Not checked:', '> not checked:', '1. Not checked:'):
            with self.subTest(prefix=prefix):
                self.assertEqual(attention.not_checked_text(f'Summary.\n{prefix} checked **5** of 70; `rules` 6-70\nNeeds you: no'),
                                 'checked 5 of 70; rules 6-70')
        for label in ('Not checked:\n- logs\n- `metrics`\n\nMore text.', 'Not checked:\n\n1. logs\n2. metrics'):
            with self.subTest(label=label):
                self.assertEqual(attention.not_checked_text(label), 'logs; metrics')
        self.assertEqual(attention.not_checked_text('**Not checked:**\nthe Codex screens'), 'the Codex screens')
        self.assertEqual(attention.not_checked_text('Not checked: first\nNot checked: second'), 'first')
        for text in (None, '', 'All checked.', 'I have not checked: the logs', '"Not checked:" marks a gap',
                     '`Not checked:` marks a gap', 'Not checked:', '```\nNot checked: inside a fence\n```',
                     'Not checked thing: x'):
            with self.subTest(text=text):
                self.assertIsNone(attention.not_checked_text(text))
        self.assertEqual(attention.not_checked_text('Not checked: ' + 'x' * 200), 'x' * (attention.LIMIT - 1) + '…')

    def test_call_text_requires_urgent_just_above_final_yes(self):
        for urgent, gap, status in (
            ('Urgent: Pick  one?', '\n', 'Needs you: yes'),
            ('**Urgent:** **Pick** `one`?', '\n\n \n', '`Needs you: yes`'),
        ):
            with self.subTest(urgent=urgent):
                self.assertEqual(attention.call_text(urgent + gap + status), 'Pick one?')
        for reply in ('Urgent: Pick one?\nNeeds you: no', 'Urgent: Pick one?', 'Needs you: yes',
                      'Urgent: **\nNeeds you: yes', 'Urgent: Pick one?\nNeeds you: yes\nExtra text'):
            with self.subTest(reply=reply):
                self.assertIsNone(attention.call_text(reply))
        quoted = '> Urgent: An example?\nThat was only an example.\nNeeds you: yes'
        self.assertIsNone(attention.call_text(quoted))
        self.assertEqual(attention.urgent_text(quoted), 'An example?')
        self.assertEqual(attention.call_text('Urgent: ' + 'x' * 400 + '\nNeeds you: yes'), 'x' * 299 + '…')

    def test_new_reply_replaces_then_removes_call_text(self):
        self.world.turn('%1', 'Urgent: First question?\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.world.turn('%1', 'Urgent: Second question?\nNeeds you: yes', 20)
        self.world.observe(entry())
        self.assertEqual(self.store.call_candidates()[0]['call'], 'Second question?')
        self.world.turn('%1', '> Urgent: Example?\nNext: Choose a plan.\nNeeds you: yes', 30)
        self.world.observe(entry())
        self.assertNotIn('call', self.store.asks['%1'])
        self.assertEqual(self.store.call_candidates(), [])
        self.assertTrue(self.store.ask('%1', 't1')['urgent'])

    def test_mark_opened_retries_when_the_ask_moves_before_the_write(self):
        self.world.turn('%1', 'Urgent: Pick one?\nNeeds you: yes', 10)
        self.world.observe(entry())
        ask = self.store.ask('%1', 't1')
        act = self.store.act

        def move_then_act(pane, thread, action, ask_id=None):
            if pane == '%1':
                with self.store.lock:
                    self.store.asks['%3'] = self.store.asks.pop('%1')
            return act(pane, thread, action, ask_id=ask_id)

        with mock.patch.object(self.store, 'act', side_effect=move_then_act):
            self.assertTrue(self.store.mark_opened('%1', ask['id'])['opened'])
        self.assertTrue(self.store.asks['%3']['opened'])

    def test_mark_opened_opens_an_ask_parked_between_panes(self):
        self.world.turn('%1', 'Urgent: Pick one?\nNeeds you: yes', 10)
        self.world.observe(entry())
        ask = self.store.ask('%1', 't1')
        with self.store.lock:
            self.store.parked['t1'] = dict(self.store.asks.pop('%1'), parked_at=self.clock.now)
        self.assertTrue(self.store.mark_opened('%1', ask['id'])['opened'])
        self.assertTrue(attention.Attention(self.path, self.clock).parked['t1']['opened'])

    def test_call_candidates_are_private_snapshots_and_mark_opened_checks_id(self):
        self.world.turn('%1', 'Urgent: Pick one?\nNeeds you: yes', 10)
        self.world.observe(entry())
        ask = self.store.ask('%1', 't1')
        self.assertNotIn('call', ask)
        candidate, = self.store.call_candidates()
        self.assertEqual(candidate, dict(id=ask['id'], pane='%1', thread='t1', call='Pick one?',
                                         grace_end=self.clock.now + attention.URGENT_GRACE,
                                         opened=False, snoozed=False, later=False))
        candidate['call'] = 'Changed snapshot'
        self.assertFalse(self.store.mark_opened('%1', 'stale'))
        # The pane is a hint: an ask that moved to another pane still opens by its id.
        self.assertTrue(self.store.mark_opened('%2', ask['id'])['opened'])
        candidate, = self.store.call_candidates()
        self.assertEqual((candidate['call'], candidate['opened']), ('Pick one?', True))

        self.store.act('%1', 't1', 'snooze', ask_id=ask['id'])
        self.assertTrue(self.store.call_candidates()[0]['snoozed'])
        self.assertFalse(self.store.call_candidates(self.clock.now + attention.SNOOZE)[0]['snoozed'])
        self.store.act('%1', 't1', 'later', ask_id=ask['id'])
        self.assertTrue(self.store.call_candidates()[0]['later'])
        for kind, due in (('approval', self.clock.now), ('reply', None), ('reply', 'soon'), ('reply', True)):
            with self.subTest(kind=kind, due=due):
                self.store.asks['%1'].update(kind=kind, ping_due=due)
                self.assertEqual(self.store.call_candidates(), [])

    def test_new_urgent_replies_notify_once_each_and_keep_the_first_since(self):
        self.world.turn('%1', 'Next: normal\nNeeds you: yes', 10)
        self.world.observe(entry())
        since = self.store.ask('%1', 't1')['since']
        self.on_urgent.assert_not_called()
        self.clock.now += 60
        reply = 'Next: normal\nUrgent: May I proceed?\nNeeds you: yes'
        self.world.turn('%1', reply, 20)
        self.world.observe(entry())
        ask = self.store.ask('%1', 't1')
        self.assertEqual((ask['urgent'], ask['next'], ask['since']), (True, 'May I proceed?', since))
        self.on_urgent.assert_not_called()
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(entry())
        self.on_urgent.assert_called_once_with(ask)
        self.world.observe(entry())
        self.world.turn('%1', reply, 30, turn_id='%1:20')  # A different live marker can still point to the same turn.
        self.world.observe(entry())
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(entry())
        self.on_urgent.assert_called_once()
        self.world.turn('%1', reply, 40)
        self.world.observe(entry())
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(entry())
        self.assertEqual(self.on_urgent.call_count, 2)
        self.world.turn('%1', 'Next: normal again\nNeeds you: yes', 50)
        self.world.observe(entry())
        self.assertFalse(self.store.ask('%1', 't1')['urgent'])
        self.assertEqual(self.on_urgent.call_count, 2)

    def test_urgent_requires_needs_you_yes(self):
        self.world.turn('%1', 'Urgent: Ignore this?\nNeeds you: no', 10)
        self.world.observe(entry())
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(entry())
        self.assertEqual(self.store.waiting(), [])
        self.on_urgent.assert_not_called()

    def test_opened_during_grace_never_pings(self):
        self.world.turn('%1', 'Urgent: Restore production?\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.on_urgent.assert_not_called()
        self.clock.now += 60
        self.store.act('%1', 't1', 'opened')
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(entry())
        self.assertTrue(self.store.ask('%1', 't1')['opened'])
        self.on_urgent.assert_not_called()

    def test_unopened_pings_once_at_the_end_of_grace_even_when_send_returns_false(self):
        self.on_urgent.return_value = False
        self.world.turn('%1', 'Urgent: Roll back production?\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.on_urgent.assert_not_called()
        self.clock.now += attention.URGENT_GRACE - 1
        self.world.observe(entry())
        self.on_urgent.assert_not_called()
        self.clock.now += 1
        self.world.observe(entry())
        self.on_urgent.assert_called_once_with(self.store.ask('%1', 't1'))
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(entry())
        self.on_urgent.assert_called_once()

    def test_urgent_callback_runs_outside_lock_with_a_public_copy_and_can_fail(self):
        locked, observed = [], []
        def notify(ask):
            locked.append(self.store.lock.locked())
            if not locked[-1]:
                saved = json.loads(self.path.read_text())['asks']['%1']
                observed.append((self.store.ask('%1', 't1'), dict(ask), saved['pinged']))
            ask['next'] = 'Do not change the stored ask'
            raise RuntimeError('notification failed')
        self.on_urgent.side_effect = notify
        self.world.turn('%1', 'Urgent: Choose?\nNeeds you: yes', 10)
        self.assertTrue(self.world.observe(entry()))
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(entry())
        self.assertEqual(locked, [False])
        ask = self.store.ask('%1', 't1')
        self.assertEqual(observed, [(ask, ask, False)])  # it counts as pinged only after the send
        self.assertNotIn('reply', observed[0][1])
        self.assertEqual(self.store.ask('%1', 't1')['next'], 'Choose?')
        self.assertTrue(json.loads(self.path.read_text())['asks']['%1']['urgent'])
        self.world.observe(entry())
        self.on_urgent.assert_called_once()

    def test_urgent_restart_does_not_notify_again_and_old_asks_default_to_false(self):
        reply = 'Urgent: Choose?\nNeeds you: yes'
        self.world.turn('%1', reply, 10)
        self.world.observe(entry())
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(entry())
        self.on_urgent.assert_called_once()
        notify = mock.Mock()
        again = attention.Attention(self.path, self.clock, on_urgent=notify)
        self.assertTrue(again.ask('%1', 't1')['urgent'])
        self.world.store = again
        self.world.observe(entry())
        notify.assert_not_called()
        data = json.loads(self.path.read_text())
        del data['asks']['%1']['ping_due']
        del data['asks']['%1']['pinged']
        self.path.write_text(json.dumps(data))
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=notify)
        self.world.observe(entry())
        notify.assert_not_called()
        del data['asks']['%1']['urgent']
        self.path.write_text(json.dumps(data))
        old = attention.Attention(self.path, self.clock, on_urgent=notify)
        self.assertFalse(old.ask('%1', 't1')['urgent'])

    def test_restart_during_grace_keeps_the_original_deadline(self):
        self.world.turn('%1', 'Urgent: Choose?\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.clock.now += attention.URGENT_GRACE - 1
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.world.observe(entry())
        self.on_urgent.assert_not_called()
        self.clock.now += 1
        self.world.observe(entry())
        self.world.observe(entry())
        self.on_urgent.assert_called_once_with(self.world.store.ask('%1', 't1'))

    def test_urgent_ping_is_suppressed_when_the_ask_changes_during_grace(self):
        for i, change in enumerate(('handled', 'clear', 'snooze', 'non-urgent', 'pane gone'), start=1):
            with self.subTest(change=change):
                pane = f'%{i}'
                self.world.turn(pane, 'Urgent: Choose?\nNeeds you: yes', 10)
                self.world.observe(entry(pane))
                entries = (entry(pane),)
                self.clock.now += 60
                if change in ('handled', 'snooze'):
                    self.store.act(pane, 't1', change)
                elif change == 'clear':
                    self.store.clear(pane, 't1')
                elif change == 'non-urgent':
                    self.world.turn(pane, 'Next: Choose later.\nNeeds you: yes', 20)
                    self.world.observe(*entries)
                    self.assertNotIn('ping_due', self.store.asks[pane])
                else:
                    entries = ()
                self.clock.now += attention.URGENT_GRACE - 60
                self.world.observe(*entries)
                self.on_urgent.assert_not_called()

    def test_snoozed_urgent_ask_never_pings_even_after_the_snooze_expires(self):
        self.world.turn('%1', 'Urgent: Restore production?\nNeeds you: yes', 10)
        self.world.observe(entry())
        ask = self.store.act('%1', 't1', 'snooze')
        self.clock.now = ask['snoozed_until'] - 1
        self.world.observe(entry())
        self.on_urgent.assert_not_called()
        self.clock.now += 1
        self.world.observe(entry())
        self.world.observe(entry())
        self.on_urgent.assert_not_called()  # snoozing means you saw it; the ask returns in Tether, not on Teams

    def test_different_urgent_reply_restarts_grace_and_resets_opened(self):
        self.world.turn('%1', 'Urgent: Restore production?\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.store.act('%1', 't1', 'opened')
        self.clock.now += attention.URGENT_GRACE - 1
        self.world.turn('%1', 'Urgent: Roll back production?\nNeeds you: yes', 20)
        self.world.observe(entry())
        self.assertFalse(self.store.ask('%1', 't1')['opened'])
        self.clock.now += attention.URGENT_GRACE - 1
        self.world.observe(entry())
        self.on_urgent.assert_not_called()
        self.clock.now += 1
        self.world.observe(entry())
        self.world.observe(entry())
        self.on_urgent.assert_called_once_with(self.store.ask('%1', 't1'))

    def test_next_falls_back_to_the_last_line_and_is_clipped(self):
        self.world.turn('%1', 'x ' * 200 + '\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.assertEqual(len(self.store.ask('%1', 't1')['next']), attention.LIMIT)
        self.assertTrue(self.store.ask('%1', 't1')['next'].endswith('…'))

    def test_reply_without_status_or_with_no_starts_nothing(self):
        self.world.turn('%1', 'Done.\nNeeds you: no', 10)
        self.world.turn('%2', 'Done.', 10)
        self.world.observe(entry(), entry('%2', 't2'))
        self.assertEqual(self.store.waiting(), [])

    def test_prompt_on_screen_starts_an_ask(self):
        self.world.status['%1'] = APPROVAL
        self.world.observe(entry())
        ask = self.store.ask('%1', 't1')
        self.assertEqual(ask['kind'], 'approval')
        self.assertIn('Run the migration?', ask['next'])

    def test_prompt_leaving_the_screen_clears_its_ask(self):
        self.world.status['%1'] = APPROVAL
        self.world.observe(entry())
        self.world.status['%1'] = {'state': 'Working'}
        self.world.observe(entry())
        self.assertIsNone(self.store.ask('%1', 't1'))

    def test_next_turn_needs_you_no_clears(self):
        self.world.turn('%1', 'Next: pick a name.\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.world.turn('%1', 'Picked one myself.\nNeeds you: no', 20)
        self.world.observe(entry())
        self.assertIsNone(self.store.ask('%1', 't1'))

    def test_a_new_turn_without_a_status_line_clears(self):
        # You answered in the terminal and the agent ran another turn: the old ask is stale.
        self.world.turn('%1', 'Next: pick a name.\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.world.turn('%1', 'Done, named it web.', 20)
        self.world.observe(entry())
        self.assertIsNone(self.store.ask('%1', 't1'))

    def test_a_later_yes_keeps_the_first_since_and_resets_opened(self):
        self.world.turn('%1', 'Next: pick a name.\nNeeds you: yes', 10)
        self.world.observe(entry())
        first = self.store.ask('%1', 't1')['since']
        self.store.act('%1', 't1', 'opened')
        self.clock.now += 600
        self.world.turn('%1', 'Next: pick a colour.\nNeeds you: yes', 20)
        self.world.observe(entry())
        ask = self.store.ask('%1', 't1')
        self.assertEqual((ask['since'], ask['next'], ask['opened']), (first, 'pick a colour.', False))

    def test_sending_text_clears(self):
        self.world.turn('%1', 'Next: pick a name.\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.assertTrue(self.store.clear('%1', 't1'))
        self.world.observe(entry())  # the same reply, read again, does not start it again
        self.assertIsNone(self.store.ask('%1', 't1'))

    def test_answering_a_prompt_does_not_restart_it_while_it_is_still_on_screen(self):
        self.world.status['%1'] = APPROVAL
        self.world.observe(entry())
        self.store.clear('%1', 't1')
        self.clock.now += attention.QUIET + 1
        self.world.observe(entry())
        self.assertIsNone(self.store.ask('%1', 't1'))
        self.world.status['%1'] = {'state': 'Working'}
        self.world.observe(entry())
        self.world.status['%1'] = APPROVAL  # the same question, asked again later
        self.world.observe(entry())
        self.assertIsNotNone(self.store.ask('%1', 't1'))

    def test_handled_clears(self):
        self.world.turn('%1', 'Next: pick a name.\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.assertIsNone(self.store.act('%1', 't1', 'handled') and None)
        self.assertIsNone(self.store.ask('%1', 't1'))
        self.world.observe(entry())
        self.assertIsNone(self.store.ask('%1', 't1'))

    def test_pane_going_away_or_changing_conversation_clears(self):
        self.world.turn('%1', 'Next: a.\nNeeds you: yes', 10)
        self.world.turn('%2', 'Next: b.\nNeeds you: yes', 10)
        self.world.observe(entry(), entry('%2', 't2'))
        self.assertEqual(len(self.store.waiting()), 2)
        self.world.turn('%2', '', 10, turn_id=None)  # The new conversation has no reply yet.
        self.world.observe(entry('%2', 't3'))
        self.assertEqual(self.store.waiting(), [])

    def test_bad_scan_and_restart_restore_open_ask_and_keep_handled_turn_quiet(self):
        self.world.turn('%1', 'Urgent: Deploy?\nNeeds you: yes', 10)
        self.world.turn('%2', 'Next: Pick a name.\nNeeds you: yes', 10)
        self.world.observe(entry(), entry('%2', 't2'))
        self.store.act('%1', 't1', 'opened')
        opened = self.store.act('%1', 't1', 'snooze')
        self.store.act('%2', 't2', 'handled')
        self.clock.now += 60
        self.world.observe(entry(agent='shell'), entry('%2', 't2', agent='shell'))
        self.assertEqual(self.store.waiting(), [])
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.world.observe(entry(), entry('%2', 't2'))
        self.assertEqual(self.world.store.ask('%1', 't1'), opened)
        self.assertIsNone(self.world.store.ask('%2', 't2'))
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(entry(), entry('%2', 't2'))
        self.on_urgent.assert_not_called()

    def test_reboot_moves_open_ask_and_keeps_handled_turn_quiet_on_new_panes(self):
        self.world.turn('%1', 'Urgent: Deploy?\nNeeds you: yes', 10, turn_id='deploy')
        self.world.turn('%2', 'Next: Pick a name.\nNeeds you: yes', 10, turn_id='name')
        self.world.observe(entry(), entry('%2', 't2'))
        opened = self.store.ask('%1', 't1')
        self.store.act('%2', 't2', 'handled')
        self.clock.now += 60
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.world.observe(entry('saved', agent='codex'))  # Discovery falls back to the last chat when tmux is down.
        self.assertEqual(self.world.store.waiting(), [])
        self.world.turn('%8', 'Urgent: Deploy?\nNeeds you: yes', None, turn_id='deploy')
        self.world.turn('%9', 'Next: Pick a name.\nNeeds you: yes', None, turn_id='name')
        self.world.observe(entry('%8'), entry('%9', 't2'))
        restored = dict(opened, pane='%8')
        self.assertEqual(self.world.store.waiting(), [restored])
        self.clock.now += attention.URGENT_GRACE - 60
        self.world.observe(entry('%8'), entry('%9', 't2'))
        self.on_urgent.assert_called_once_with(restored)

    def test_conversation_change_parks_reply_but_discards_prompt(self):
        self.world.turn('%1', 'Next: Deploy?\nNeeds you: yes', 10, turn_id='deploy')
        self.world.status['%2'] = APPROVAL
        self.world.observe(entry(), entry('%2', 't2'))
        original = self.store.ask('%1', 't1')
        self.world.status['%1'] = {'state': 'Working'}
        self.world.observe(entry('%1', 'other'))
        self.assertEqual(self.store.waiting(), [])
        self.world.status['%2'] = {'state': 'Working'}
        self.world.observe(entry(), entry('%2', 't2'))
        self.assertEqual(self.store.waiting(), [original])

    def test_same_words_in_a_new_turn_raise_a_new_ask_after_handled(self):
        reply = 'Next: deploy?\nNeeds you: yes'
        self.world.turn('%1', reply, 10)
        self.world.observe(entry())
        self.store.act('%1', 't1', 'handled')
        self.clock.now += 20
        self.world.turn('%1', reply, 20)
        self.world.observe(entry())
        self.assertEqual([(ask['next'], ask['since']) for ask in self.store.waiting()], [('deploy?', self.clock.now)])

    def test_cleared_reply_and_no_reply_stay_cleared_after_restart(self):
        self.world.turn('%1', 'Next: deploy?\nNeeds you: yes', 10)
        self.world.turn('%2', 'Next: review?\nNeeds you: yes', 10)
        panes = (entry(), entry('%2', 't2'))
        self.world.observe(*panes)
        self.store.clear('%1', 't1')
        self.world.turn('%2', 'Reviewed.\nNeeds you: no', 20)
        self.world.observe(*panes)
        self.assertEqual(self.store.waiting(), [])
        self.world.observe()
        self.world.store = attention.Attention(self.path, self.clock)
        self.world.observe(*panes)
        self.assertEqual(self.world.store.waiting(), [])

    def test_stale_codex_turn_stays_handled_after_newer_turn_and_restart(self):
        pane = entry(agent='codex')
        reply = 'Next: deploy?\nNeeds you: yes'
        self.world.turn('%1', reply, 10, turn_id='A')
        self.world.observe(pane)
        self.store.act('%1', 't1', 'handled')
        self.world.turn('%1', 'Done.\nNeeds you: no', 20, turn_id='B')
        self.world.observe(pane)
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.world.turn('%1', reply, 20, turn_id='A')
        self.world.observe(pane)
        self.assertEqual(self.world.store.waiting(), [])
        self.assertEqual(json.loads(self.path.read_text())['turns']['t1']['turn'], 'B')

    def test_stale_turn_from_old_store_does_not_clear_newer_ask(self):
        self.path.write_text(json.dumps({'turns': {'t1': {'turn': 0, 'at': self.clock.now}}}))
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        pane = entry(agent='antigravity')
        self.world.turn('%1', 'Next: deploy?\nNeeds you: yes', 20, turn_id=1)
        self.world.observe(pane)
        self.world.turn('%1', 'Done.\nNeeds you: no', 30, turn_id=0)
        self.world.observe(pane)
        self.assertEqual([ask['next'] for ask in self.world.store.waiting()], ['deploy?'])

    def test_turn_history_retains_the_latest_fifty_ids_across_restart(self):
        pane = entry(agent='antigravity')
        for step in range(51):
            self.world.turn('%1', 'Done.\nNeeds you: no', step, turn_id=step)
            self.world.observe(pane)
        self.assertEqual(json.loads(self.path.read_text())['turns']['t1'].get('history'), list(range(1, 51)))
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.world.turn('%1', 'Next: deploy?\nNeeds you: yes', 51, turn_id=1)
        self.world.observe(pane)
        self.assertEqual(self.world.store.waiting(), [])

    def test_upgrade_adopts_old_digests_without_changing_asks(self):
        reply = 'Urgent: Deploy?\nNeeds you: yes'
        digest = hashlib.sha256(reply.encode()).hexdigest()[:24]
        original = dict(pane='%1', thread='t1', since=self.clock.now - 500, next='Deploy?', kind='reply',
                        opened=True, snoozed_until=None, urgent=True)
        self.path.write_text(json.dumps({'version': 1, 'asks': {'%1': dict(original, reply=digest)},
                                         'seen': {'%2': {'thread': 't2', 'reply': digest}}}))
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        panes = (entry(), entry('%2', 't2'))
        for pane in ('%1', '%2'):
            self.world.turn(pane, reply, 10)
        self.world.observe(*panes)
        ask = self.world.store.waiting()[0]
        self.assertEqual(ask, dict(original, id=ask['id'], asked_at=original['since'], later=None))
        data = json.loads(self.path.read_text())
        self.assertEqual(data['turns'], {'t1': {'turn': '%1:10', 'history': ['%1:10'], 'at': self.clock.now},
                                         't2': {'turn': '%2:10', 'history': ['%2:10'], 'at': self.clock.now}})
        self.world.turn('%2', reply, 20)
        self.world.observe(*panes)
        self.assertEqual(self.world.store.ask('%2', 't2')['since'], self.clock.now)
        data = json.loads(self.path.read_text())
        self.assertNotIn('reply', data['asks']['%2'])
        self.assertNotIn('reply', data['seen'].get('%2', {}))

    def test_upgrade_moves_legacy_asks_by_conversation_across_restarts(self):
        reply = 'Urgent: Deploy?\nNeeds you: yes'
        digest = hashlib.sha256(reply.encode()).hexdigest()[:24]
        original = dict(pane='%1', thread='t1', since=self.clock.now - 500, next='Deploy?', kind='reply',
                        opened=True, snoozed_until=None, urgent=True)
        for source in ('handled', 'open'):
            with self.subTest(source=source):
                seen = {'%1': {'thread': 't1', 'reply': digest}} if source == 'handled' else {}
                asks = {'%1': dict(original, reply=digest)} if source == 'open' else {}
                self.path.write_text(json.dumps({'seen': seen, 'asks': asks}))
                self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
                self.world.observe()
                saved = json.loads(self.path.read_text())
                self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
                self.world.turn('%8', reply, 10, turn_id='deploy')
                self.world.observe(entry('%8'))
                expected = [dict(original, pane='%8', id=saved['parked']['t1']['id'],
                                 asked_at=original['since'], later=None)] if source == 'open' else []
                self.assertEqual(self.world.store.waiting(), expected)
                self.assertIn('t1', saved.get('legacy', {}))
                self.assertNotIn('t1', json.loads(self.path.read_text())['legacy'])

    def test_upgrade_legacy_digest_expires_from_first_load(self):
        reply = 'Next: deploy?\nNeeds you: yes'
        digest = hashlib.sha256(reply.encode()).hexdigest()[:24]
        self.path.write_text(json.dumps({'seen': {'%1': {'thread': 't1', 'reply': digest}}}))
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.world.observe()
        self.clock.now += 20 * 86400
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.clock.now += 11 * 86400
        self.world.turn('%1', reply, 10)
        self.world.observe(entry())
        self.assertEqual([ask['since'] for ask in self.world.store.waiting()], [self.clock.now])

    def test_empty_reply_retries_the_same_finished_marker(self):
        self.world.turn('%1', '', 10, turn_id=None)
        self.world.observe(entry())
        self.world.turn('%1', 'Next: deploy?\nNeeds you: yes', 10, turn_id='deploy')
        self.world.observe(entry())
        self.assertEqual([ask['next'] for ask in self.store.waiting()], ['deploy?'])

    def test_upgrade_adopts_legacy_reply_after_empty_startup_read(self):
        reply = 'Next: deploy?\nNeeds you: yes'
        digest = hashlib.sha256(reply.encode()).hexdigest()[:24]
        self.path.write_text(json.dumps({'seen': {'%1': {'thread': 't1', 'reply': digest}}}))
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.world.turn('%1', '', 10, turn_id=None)
        self.world.observe(entry())
        self.world.turn('%1', reply, 20, turn_id='deploy')
        self.world.observe(entry())
        self.assertEqual(self.world.store.waiting(), [])
        self.assertEqual(json.loads(self.path.read_text())['turns']['t1']['turn'], 'deploy')

    def test_empty_reply_does_not_count_as_first_successful_read_without_turn_id(self):
        reply = 'Next: deploy?\nNeeds you: yes'
        self.world.turn('%1', '', 10, turn_id=None)
        self.world.observe(entry())
        self.world.turn('%1', reply, 20, turn_id=None)
        self.world.observe(entry())
        self.assertEqual(self.store.waiting(), [])
        self.world.turn('%1', reply, 30, turn_id=None)
        self.world.observe(entry())
        self.assertEqual([ask['next'] for ask in self.store.waiting()], ['deploy?'])

    def test_missing_turn_id_needs_a_live_turn_end_not_a_file_change(self):
        reply = 'Next: deploy?\nNeeds you: yes'
        versions = iter(range(100))
        observe = lambda: self.store.observe([entry()], lambda e: {'state': 'Idle'}, lambda e: (reply, None),
                                             lambda e: self.world.finished.get('%1'), lambda e: next(versions))
        self.world.finished['%1'] = 10
        observe()
        observe()  # a token-count record changes the file, not the turn end
        self.assertEqual(self.store.waiting(), [])
        self.world.finished['%1'] = 20
        observe()
        self.assertEqual([ask['next'] for ask in self.store.waiting()], ['deploy?'])

    def test_missing_turn_id_requires_a_live_turn_end(self):
        reply = 'Next: deploy?\nNeeds you: yes'
        self.world.turn('%1', reply, None, turn_id=None)
        self.world.observe(entry())
        self.assertEqual(self.store.waiting(), [])
        self.world.turn('%1', reply, 10, turn_id=None)
        self.world.observe(entry())
        self.assertEqual([ask['next'] for ask in self.store.waiting()], ['deploy?'])
        self.store.act('%1', 't1', 'handled')
        self.world.turn('%1', reply, None, turn_id=None)
        self.world.observe(entry())
        self.assertEqual(self.store.waiting(), [])
        self.world.turn('%1', reply, 10, turn_id=None)
        self.world.store = attention.Attention(self.path, self.clock)
        self.world.observe(entry())
        self.assertEqual(self.world.store.waiting(), [])

    def test_live_handled_turn_stays_quiet_after_thirty_one_days_and_restart(self):
        pane = entry()
        self.world.turn('%1', 'Next: deploy?\nNeeds you: yes', 10)
        self.world.observe(pane)
        self.store.act('%1', 't1', 'handled')
        self.clock.now += 31 * 86400
        self.world.observe(pane)
        self.world.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent)
        self.world.observe(pane)
        self.assertEqual(self.world.store.waiting(), [])

    def test_live_working_conversation_refreshes_turn_age_at_most_once_a_day(self):
        pane = entry(agent='codex')
        self.world.turn('%1', 'Done.\nNeeds you: no', 10)
        self.world.observe(pane)
        self.world.status['%1'] = {'state': 'Working'}
        self.clock.now += 86401
        self.assertTrue(self.world.observe(pane))
        refreshed = json.loads(self.path.read_text())['turns']['t1']['at']
        self.assertEqual(refreshed, self.clock.now)
        self.clock.now += 3600
        self.assertFalse(self.world.observe(pane))
        self.assertEqual(json.loads(self.path.read_text())['turns']['t1']['at'], refreshed)

    def test_prunes_only_turns_and_parked_asks_older_than_thirty_days(self):
        reply = 'Next: deploy?\nNeeds you: yes'
        for pane in ('%1', '%2'):
            self.world.turn(pane, reply, 10)
        self.world.observe(entry(), entry('%2', 't2'))
        self.store.act('%2', 't2', 'handled')
        self.world.observe()
        self.clock.now += 30 * 86400
        self.world.turn('%3', reply, 10)
        self.world.observe(entry('%3', 't3'))
        self.world.observe()
        data = json.loads(self.path.read_text())
        self.assertEqual(set(data['turns']), {'t1', 't2', 't3'})
        self.assertEqual(set(data['parked']), {'t1', 't3'})
        self.clock.now += 1
        self.store.set_digest(True, 9)
        data = json.loads(self.path.read_text())
        self.assertEqual(set(data['turns']), {'t3'})
        self.assertEqual(set(data['parked']), {'t3'})

    def test_snooze_hides_for_a_day_then_returns_with_its_first_since(self):
        self.world.turn('%1', 'Next: a.\nNeeds you: yes', 10)
        self.world.observe(entry())
        since = self.store.ask('%1', 't1')['since']
        snoozed = self.store.act('%1', 't1', 'snooze')
        self.assertEqual(snoozed['snoozed_until'], self.clock.now + attention.SNOOZE)
        self.assertEqual((self.store.waiting(), self.store.snoozed()), ([], 1))
        self.clock.now += attention.SNOOZE + 1
        self.world.observe(entry())
        ask = self.store.waiting()[0]
        self.assertEqual((ask['since'], ask['snoozed_until'], self.store.snoozed()), (since, None, 0))

    def test_opened_only_marks_it_opened(self):
        self.world.turn('%1', 'Next: a.\nNeeds you: yes', 10)
        self.world.observe(entry())
        ask = self.store.act('%1', 't1', 'opened')
        self.assertTrue(ask['opened'])
        self.assertEqual(len(self.store.waiting()), 1)

    def test_stale_conversation_is_refused(self):
        self.world.turn('%1', 'Next: a.\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.assertIs(self.store.act('%1', 'old', 'handled'), False)
        self.assertFalse(self.store.clear('%1', 'old'))
        self.assertIsNotNone(self.store.ask('%1', 't1'))
        self.assertIsNone(self.store.ask('%1', 'old'))

    def test_restart_reloads_asks_and_does_not_raise_a_cleared_reply_again(self):
        self.world.turn('%1', 'Next: a.\nNeeds you: yes', 10)
        self.world.turn('%2', 'Next: b.\nNeeds you: yes', 10)
        self.world.observe(entry(), entry('%2', 't2'))
        self.store.act('%1', 't1', 'snooze')
        self.store.act('%2', 't2', 'handled')
        data = json.loads(self.path.read_text())
        self.assertEqual(set(data['asks']), {'%1'})
        again = attention.Attention(self.path, self.clock)
        World.__init__(self.world, again)
        self.world.turn('%1', 'Next: a.\nNeeds you: yes', 10)
        self.world.turn('%2', 'Next: b.\nNeeds you: yes', 10)
        self.world.observe(entry(), entry('%2', 't2'))
        self.assertEqual(again.ask('%1', 't1')['snoozed_until'], self.clock.now + attention.SNOOZE)
        self.assertIsNone(again.ask('%2', 't2'))

    def test_skips_shell_ambiguous_and_pending_panes(self):
        for pane in ('%1', '%2', '%3'):
            self.world.turn(pane, 'Next: a.\nNeeds you: yes', 10)
        self.world.observe(entry(agent='shell'), entry('%2', ambiguous=True), entry('%3', None, pending_conversation=True))
        self.assertEqual(self.store.waiting(), [])

    def test_waiting_is_oldest_first(self):
        self.world.turn('%2', 'Next: b.\nNeeds you: yes', 10)
        self.world.observe(entry('%2', 't2'))
        self.clock.now += 50
        self.world.turn('%1', 'Next: a.\nNeeds you: yes', 10)
        self.world.observe(entry(), entry('%2', 't2'))
        self.assertEqual([ask['pane'] for ask in self.store.waiting()], ['%2', '%1'])

    def test_digest_is_off_by_default_and_sends_once_a_day(self):
        self.world.turn('%1', 'Next: a.\nNeeds you: yes', 10)
        self.world.observe(entry())
        zone = tether_zone.zone()
        morning = datetime(2026, 11, 8, 9, 5, tzinfo=zone)
        self.assertIsNone(self.store.digest_due(morning))
        self.store.set_digest(True, 9)
        self.assertIsNone(self.store.digest_due(datetime(2026, 11, 8, 8, 59, tzinfo=zone)))
        self.clock.now += 3 * 86400
        payload = self.store.digest_due(morning)
        self.assertEqual(payload['body'], '1 tab waits on you, oldest 3 days.')
        self.assertIsNone(self.store.digest_due(datetime(2026, 11, 8, 15, tzinfo=zone)))
        with self.assertRaises(ValueError):
            self.store.set_digest(True, 24)

    def test_digest_uses_the_preference_hour_and_day(self):
        self.enterContext(mock.patch.object(prefs_sync, 'FILE', self.path.with_name('prefs.json')))
        prefs_sync.save({'timeZone': 'America/New_York'})
        self.world.turn('%1', 'Next: a.\nNeeds you: yes', 10)
        self.world.observe(entry())
        self.store.set_digest(True, 20)
        at = datetime(2026, 11, 19, 1, tzinfo=timezone.utc).timestamp()
        # New York reaches 20:00 on the 18th while Kolkata is at 06:30 on the 19th.
        with mock.patch.object(tether_zone.time, 'time', return_value=at - 60):
            self.assertIsNone(self.store.digest_due())
        with mock.patch.object(tether_zone.time, 'time', return_value=at):
            self.assertEqual(self.store.digest_due()['title'], 'Waiting on you')
            self.assertEqual(self.store.digest['sent'], '2026-11-18')
            self.assertIsNone(self.store.digest_due())


    def test_digest_includes_lesson_review_with_or_without_asks(self):
        zone = tether_zone.zone()
        for asks in (False, True):
            for reason, count in (('disputed', 7), ('new', 7), ('time', 20)):
                with self.subTest(asks=asks, reason=reason):
                    self.store.set_digest(True, 9)
                    self.store.digest['sent'] = None
                    self.review.return_value = {'due': True, 'reason': reason, 'new': 5, 'disputed': 2, 'total': 20}
                    if asks:
                        self.world.turn('%1', 'Next: choose.\nNeeds you: yes', 10)
                        self.world.observe(entry())
                    payload = self.store.digest_due(datetime(2026, 11, 8, 9, 5, tzinfo=zone))
                    expected = (f'1 tab waits on you, oldest 1 minutes. {count} lessons to review.' if asks
                                else f'Lessons to review: {count}.')
                    self.assertEqual(payload['body'], expected)
                    self.assertEqual(payload['url'], '/chat/?go=attention')
                    self.assertIsNone(self.store.digest_due(datetime(2026, 11, 8, 15, tzinfo=zone)))

    def test_digest_review_count_of_one_is_singular(self):
        self.store.set_digest(True, 9)
        self.review.return_value = {'due': True, 'reason': 'disputed', 'new': 0, 'disputed': 1, 'total': 4}
        self.world.turn('%1', 'Next: choose.\nNeeds you: yes', 10)
        self.world.observe(entry())
        payload = self.store.digest_due(datetime(2026, 11, 8, 9, 5, tzinfo=tether_zone.zone()))
        self.assertEqual(payload['body'], '1 tab waits on you, oldest 1 minutes. 1 lesson to review.')

    def test_digest_review_error_keeps_previous_behavior(self):
        zone = tether_zone.zone()
        self.store.set_digest(True, 9)
        self.review.side_effect = RuntimeError('review unavailable')
        self.assertIsNone(self.store.digest_due(datetime(2026, 11, 8, 9, tzinfo=zone)))
        self.world.turn('%1', 'Next: choose.\nNeeds you: yes', 10)
        self.world.observe(entry())
        payload = self.store.digest_due(datetime(2026, 11, 9, 9, tzinfo=zone))
        self.assertEqual(payload['body'], '1 tab waits on you, oldest 1 minutes.')


class Handler:
    def __init__(self, path):
        self.path, self.sent = path, None

    def respond(self, status, payload):
        self.sent = (status, payload)


def blocking_footer(question):
    return f'**What I need from you:**\n\n1. {question}\n\nNext: {question}\n\nNeeds you: yes'


class BlockingFollowupTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'attention.json'
        self.clock = Clock(datetime(2026, 10, 5, 9, tzinfo=timezone.utc).timestamp())
        self.log = FakeLog(self.clock)
        self.world = World(None)
        self.restart()
        self.enterContext(mock.patch.object(tether_zone, 'zone', return_value=timezone.utc))
        self.prepare = self.enterContext(mock.patch.object(attention.urgent_ping, 'ask_digest_argv', return_value=['post']))
        self.send = self.enterContext(mock.patch.object(attention.urgent_ping, 'send_ask_digest', return_value=True))
        self.thread = self.enterContext(mock.patch.object(attention.threading, 'Thread'))
        self.thread.side_effect = lambda *, target, args, daemon: mock.Mock(start=lambda: target(*args))

    def restart(self):
        self.store = self.world.store = attention.Attention(self.path, self.clock, log=self.log, on_urgent=mock.Mock())

    def observe(self, *panes):
        self.world.observe(*panes, followup_for=lambda e: e.get('personal', True))

    def test_unanswered_ask_in_another_project_gets_one_named_followup(self):
        tab = entry('%82', 't82', 'codex', pane_name='Ledger import', label='Finance')
        idle = entry('%83', 't83', label='Docs')
        question = 'Confirm the source ledger before import.'
        self.world.turn('%82', blocking_footer(question), 1)
        self.world.turn('%83', 'Finished the guide.\nNeeds you: no', 1)
        self.observe(tab, idle)
        self.store.act('%82', 't82', 'opened')
        self.clock.now += attention.STALE - 1
        self.observe(tab, idle)
        self.send.assert_not_called()
        self.clock.now += 1
        self.observe(tab, idle)
        self.prepare.assert_called_once_with([{'pane': '%82', 'name': 'Ledger import', 'next': question}], self.clock.now)
        self.send.assert_called_once_with(['post'])
        self.assertEqual([ask['pane'] for ask in self.store.waiting()], ['%82'])
        self.restart()
        self.observe(tab, idle)
        self.send.assert_called_once()
        [ask] = self.store.later_asks()
        self.assertEqual(ask['pane'], '%82')
        self.assertEqual(self.log.entries[0]['detail']['tab'], 'Ledger import')
        self.store.act('%82', 't82', 'back', ask_id=ask['id'], entry_id=ask['later']['entry'])
        self.clock.now += attention.STALE
        self.observe(tab, idle)
        self.send.assert_called_once()
        self.assertEqual([ask['pane'] for ask in self.store.waiting()], ['%82'])

    def test_invitation_to_keep_working_is_not_a_structured_blocker(self):
        for reply in ('Next: Follow up if you want.\nNeeds you: yes',
                      'What I need from you:\nA. Choose.\nNext: Choose.\nNeeds you: yes',
                      'What I need from you:\n1. Choose.\nNeeds you: yes',
                      'What I need from you:\n1. Choose.\nNext: Choose.\nNeeds you: no',
                      'Pick the service.\nWhat I need from you:\n1. Next: Choose.\nNeeds you: yes',
                      '```md\n' + blocking_footer('Demo only'),
                      blocking_footer('Choose.').replace('Needs you:', 'Urgent: Production is down.\nNeeds you:')):
            with self.subTest(reply=reply):
                self.assertFalse(attention.blocking_reply(reply))
        self.assertTrue(attention.blocking_reply(blocking_footer('Give the reference.')))
        self.assertTrue(attention.blocking_reply(
            'What I need from you:\n1. Run the import.\n   ```\n   ledger verify\n   ```\n'
            '2) **Next:** Run the import.\nNeeds you: yes'))

    def test_known_nonpersonal_replies_follow_legacy_rule_and_uncertain_ownership_waits(self):
        tabs = [entry('%1', 't1', personal=False), entry('%2', 't2', personal=None)]
        for tab in tabs:
            self.world.turn(tab['id'], blocking_footer('Pick the service.'), 1)
        self.observe(*tabs)
        self.clock.now += attention.STALE
        self.observe(*tabs)
        self.send.assert_not_called()
        self.assertEqual([ask['pane'] for ask in self.store.later_asks()], ['%1'])
        self.assertEqual([ask['pane'] for ask in self.store.waiting()], ['%2'])

    def test_definite_failure_retries_and_unknown_delivery_stays_visible_across_restart(self):
        tab = entry()
        self.world.turn('%1', blocking_footer('Provide the reference.'), 1)
        self.observe(tab)
        self.clock.now += attention.STALE
        self.send.side_effect = [False, None]
        self.observe(tab)
        self.restart()
        self.clock.now += attention.FOLLOWUP_RETRY - 1
        self.observe(tab)
        self.send.assert_called_once()
        self.clock.now += 1
        self.observe(tab)
        self.assertEqual(self.send.call_count, 2)
        self.restart()
        self.clock.now += attention.STALE * 2
        self.observe(tab)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(len(self.store.waiting()), 1)
        self.log.record.assert_not_called()

    def test_stopped_blocker_waits_for_idle_before_sending_or_moving(self):
        tab = entry()
        self.world.turn('%1', blocking_footer('Confirm the contract number.'), 1)
        self.observe(tab)
        self.clock.now += attention.STALE
        self.world.status['%1'] = {'state': 'Stopped'}
        self.observe(tab)
        self.send.assert_not_called()
        self.assertEqual(len(self.store.waiting()), 1)
        self.log.record.assert_not_called()
        self.world.status['%1'] = {'state': 'Idle'}
        self.observe(tab)
        self.send.assert_called_once()
        self.world.status['%1'] = {'state': 'Stopped'}
        self.observe(tab)
        self.assertEqual(len(self.store.waiting()), 1)
        self.log.record.assert_not_called()
        self.world.status['%1'] = {'state': 'Idle'}
        self.observe(tab)
        self.assertEqual(len(self.store.later_asks()), 1)
        self.send.assert_called_once()

    def test_restart_before_dispatch_can_send_the_reserved_ask(self):
        tab = entry()
        self.world.turn('%1', blocking_footer('Approve the report.'), 1)
        self.observe(tab)
        launch = self.thread.side_effect
        self.thread.side_effect = None
        self.clock.now += attention.STALE
        self.observe(tab)
        self.thread.return_value.start.assert_called_once()
        self.send.assert_not_called()
        # The old worker never got to the dispatch boundary.
        self.restart()
        self.thread.side_effect = launch
        self.observe(tab)
        self.send.assert_called_once()
        self.observe(tab)
        self.assertEqual(len(self.store.later_asks()), 1)

    def test_restart_after_dispatch_started_does_not_send_twice(self):
        tab = entry()
        self.world.turn('%1', blocking_footer('Confirm the report.'), 1)
        self.observe(tab)
        self.clock.now += attention.STALE
        self.send.side_effect = lambda argv: self.restart()
        self.observe(tab)
        self.clock.now += attention.STALE
        self.observe(tab)
        self.send.assert_called_once()
        self.assertEqual(len(self.store.waiting()), 1)
        self.log.record.assert_not_called()

    def test_failure_to_save_a_definite_refusal_does_not_lose_the_retry(self):
        tab = entry()
        self.world.turn('%1', blocking_footer('Approve the report.'), 1)
        self.observe(tab)
        self.clock.now += attention.STALE
        save = self.store._save
        self.send.side_effect = [False, True]
        with mock.patch.object(self.store, '_save', side_effect=lambda now: not self.send.called and save(now)):
            self.observe(tab)
        self.assertEqual(json.loads(self.path.read_text())['asks']['%1']['followup'], 'pending')
        self.observe(tab)  # persist the refusal after storage recovers
        self.restart()
        self.clock.now += attention.FOLLOWUP_RETRY
        self.observe(tab)
        self.assertEqual(self.send.call_count, 2)

    def test_deferral_and_answer_during_delivery_do_not_move_an_ask(self):
        tab = entry()
        self.world.turn('%1', blocking_footer('Approve a budget.'), 1)
        self.observe(tab)
        self.clock.now += attention.STALE
        self.prepare.return_value = None
        self.observe(tab)
        self.send.assert_not_called()
        self.assertEqual(len(self.store.waiting()), 1)
        self.prepare.return_value = ['post']
        self.send.side_effect = lambda argv: self.store.clear('%1', 't1')
        self.observe(tab)
        self.observe(tab)
        self.send.assert_called_once()
        self.assertEqual(self.store.waiting(), [])
        self.log.record.assert_not_called()

    def test_save_failure_prevents_delivery_and_preserves_attention(self):
        tab = entry()
        self.world.turn('%1', blocking_footer('Confirm the account.'), 1)
        self.observe(tab)
        self.clock.now += attention.STALE
        with mock.patch.object(self.store, '_save', return_value=False):
            self.observe(tab)
        self.send.assert_not_called()
        self.assertEqual(len(self.store.waiting()), 1)
        self.observe(tab)
        self.send.assert_called_once()

    def test_answers_before_dispatch_cancel_the_reserved_batch(self):
        tab = entry()
        self.world.turn('%1', blocking_footer('Confirm the account.'), 1)
        self.observe(tab)
        worker = mock.Mock()
        self.thread.side_effect = None
        self.thread.return_value = worker
        self.clock.now += attention.STALE
        self.observe(tab)
        worker.start.assert_called_once()
        self.store.clear('%1', 't1')
        call = self.thread.call_args.kwargs
        call['target'](*call['args'])
        self.send.assert_not_called()
        self.assertFalse(self.store.followup['day'])

    def test_question_that_crosses_24_hours_after_the_slot_waits_for_the_next_slot(self):
        self.store.set_digest(False, 10)
        tab = entry()
        self.clock.now += 2 * 3600
        self.world.turn('%1', blocking_footer('Approve the account.'), 1)
        self.observe(tab)
        self.clock.now += attention.STALE
        self.observe(tab)
        self.send.assert_not_called()
        self.clock.now += attention.STALE - 3600
        self.observe(tab)
        self.send.assert_called_once()

    def test_snooze_restarts_wait_and_stale_off_still_allows_a_digest(self):
        tab = entry()
        self.world.turn('%1', blocking_footer('Provide the report.'), 1)
        self.observe(tab)
        self.store.act('%1', 't1', 'snooze')
        self.store.set_rules(False)
        self.clock.now += attention.STALE
        self.observe(tab)
        self.send.assert_not_called()
        self.clock.now += attention.STALE
        self.observe(tab)
        self.send.assert_called_once()
        self.observe(tab)
        self.assertEqual(len(self.store.waiting()), 1)
        self.log.record.reset_mock()
        self.clock.now += attention.STALE
        self.observe(tab)
        self.send.assert_called_once()
        self.log.record.assert_not_called()

    def test_batches_oldest_first_and_carries_overflow_to_next_day(self):
        tabs = [entry(f'%{i}', f't{i}') for i in range(1, attention.FOLLOWUP_LIMIT + 2)]
        self.clock.now -= 60
        for index, tab in enumerate(tabs):
            self.world.turn(tab['id'], blocking_footer('Approve the document.'), 1)
            self.observe(*tabs[:index + 1])
            self.clock.now += 1
        self.clock.now += attention.STALE + 60
        self.observe(*reversed(tabs))
        first = self.prepare.call_args.args[0]
        self.assertEqual([row['pane'] for row in first], [tab['id'] for tab in tabs[:-1]])
        self.observe(*tabs)
        self.send.assert_called_once()
        self.assertEqual([ask['pane'] for ask in self.store.waiting()], [tabs[-1]['id']])
        self.clock.now += attention.STALE
        self.observe(*tabs)
        self.assertEqual([row['pane'] for row in self.prepare.call_args.args[0]], [tabs[-1]['id']])
        self.assertEqual(self.send.call_count, 2)

    def test_restart_reads_a_legacy_reply_and_leaves_existing_later_asks_in_place(self):
        waiting, later = entry(), entry('%2', 't2')
        for tab in (waiting, later):
            self.world.turn(tab['id'], blocking_footer('Confirm the handover.'), 1)
        self.observe(waiting, later)
        self.store.act('%2', 't2', 'later')
        saved = json.loads(self.path.read_text())
        for ask in saved['asks'].values():
            del ask['blocking']
            ask['moved'] = []
        self.path.write_text(json.dumps(saved))
        self.restart()
        self.clock.now += attention.STALE
        self.observe(waiting, later)
        self.assertEqual([row['pane'] for row in self.prepare.call_args.args[0]], ['%1'])
        after = json.loads(self.path.read_text())
        self.assertEqual(after['asks']['%2'], saved['asks']['%2'])


class StaleAskTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'attention.json'
        self.clock = Clock(datetime(2026, 11, 5, 10, tzinfo=tether_zone.zone()).timestamp())
        self.log = FakeLog(self.clock)
        self.on_urgent = mock.Mock()
        self.store = attention.Attention(self.path, self.clock, on_urgent=self.on_urgent, log=self.log)
        self.world = World(self.store)
        self.pane = entry(pane_name='A named tab', label='Fallback label')

    def start_reply(self, text='Next: Choose?', at=10):
        self.world.turn('%1', f'{text}\nNeeds you: yes', at)
        self.world.observe(self.pane)
        return self.store.ask('%1', 't1')

    def test_current_idle_reply_moves_once_with_audit_and_stays_in_later(self):
        ask = self.start_reply()
        self.clock.now += 25 * 3600
        self.assertTrue(self.world.observe(self.pane))
        self.world.observe(self.pane)
        self.log.record.assert_called_once_with(
            'auto.stale_ask', 'Moved an ask from 5 Nov to Later', actor={'source': 'server'},
            pane='%1', thread='t1', ask=ask['id'], tab='A named tab', rule='Stale ask')
        self.assertEqual(self.store.waiting(), [])
        moved = self.store.ask('%1', 't1')
        self.assertEqual(moved['later'], {'at': self.clock.now, 'by': 'rule', 'entry': self.log.entries[0]['id']})
        self.assertEqual(self.store.later_asks(), [moved])
        self.world.observe()
        self.clock.now += attention.RETENTION + 1
        self.store = self.world.store = attention.Attention(self.path, self.clock, log=self.log)
        self.world.turn('%8', 'Next: Choose?\nNeeds you: yes', 10, turn_id='%1:10')
        self.world.observe(entry('%8'))
        self.assertEqual(self.store.later_asks(), [dict(moved, pane='%8')])
        self.assertEqual(self.store.automation_log()['entries'], [])
        self.assertEqual(self.store.handled_today(), 0)

    def test_stale_rule_requires_every_eligibility_condition(self):
        for case in ('too young', 'working', 'prompt', 'urgent', 'snoozed', 'stay', 'rule off', 'newer turn'):
            with self.subTest(case=case):
                self.store = attention.Attention(self.path.parent / f'{case}.json', self.clock,
                                                 on_urgent=self.on_urgent, log=self.log)
                self.world = World(self.store)
                if case == 'prompt':
                    self.world.status['%1'] = APPROVAL
                    self.world.observe(self.pane)
                else:
                    self.start_reply('Urgent: Choose?' if case == 'urgent' else 'Next: Choose?')
                self.clock.now += (23 if case == 'too young' else 25) * 3600
                if case == 'working':
                    self.world.status['%1'] = {'state': 'Working'}
                elif case == 'snoozed':
                    self.store.act('%1', 't1', 'snooze')
                elif case == 'stay':
                    self.store.act('%1', 't1', 'later')
                    self.store.act('%1', 't1', 'back')
                elif case == 'rule off':
                    self.store.set_rules(False)
                elif case == 'newer turn':
                    self.store.turns['t1']['turn'] = 'newer'
                self.world.observe(self.pane)
                self.assertIsNone(self.store.ask('%1', 't1')['later'])
                self.assertFalse(any(row['kind'] == 'auto.stale_ask' for row in self.log.entries))

    def test_empty_reads_at_restart_and_after_version_change_cannot_move_ask(self):
        ask = self.start_reply()
        self.clock.now += 25 * 3600
        for restart in (False, True):
            with self.subTest(restart=restart):
                if restart:
                    self.store = self.world.store = attention.Attention(self.path, self.clock, log=self.log)
                finished, version = mock.Mock(return_value=10), mock.Mock(return_value='changed')
                self.store.observe([self.pane], lambda e: {'state': 'Stopped'}, lambda e: ('', None), finished, version)
                self.assertEqual(self.store.ask('%1', 't1'), ask)
                finished.assert_called_once_with(self.pane)
                version.assert_called_once_with(self.pane)
        self.log.record.assert_not_called()
        self.world.observe(self.pane)
        self.assertEqual(self.store.later_asks()[0]['id'], ask['id'])

    def test_restart_moves_only_the_latest_reply_without_a_turn_id(self):
        self.world.turn('%1', 'Previous reply', 10, turn_id=None)
        self.world.observe(self.pane)
        reply = 'Next: Choose?\nNeeds you: yes'
        self.world.turn('%1', reply, 20, turn_id=None)
        self.world.observe(self.pane)
        ask = self.store.ask('%1', 't1')
        self.assertIsNotNone(ask)
        saved = self.path.read_text()
        self.clock.now += 25 * 3600
        for latest, finished in (('Needs you: yes', 30), ('Needs you: no', 30), (reply, None), (reply, 20)):
            with self.subTest(latest=latest, finished=finished):
                self.path.write_text(saved)
                self.log = FakeLog(self.clock)
                self.store = self.world.store = attention.Attention(self.path, self.clock, log=self.log)
                self.world.turn('%1', latest, finished, turn_id=None)
                self.world.observe(self.pane)
                moved = finished == 20
                self.assertEqual(self.store.later_asks() != [], moved)
                self.assertEqual(self.store.ask('%1', 't1')['id'], ask['id'])
                self.assertEqual(len(self.log.entries), int(moved))

    def test_snooze_return_restarts_the_stale_clock(self):
        self.start_reply()
        self.clock.now += 6 * 3600
        snoozed = self.store.act('%1', 't1', 'snooze')
        self.clock.now = snoozed['snoozed_until']
        self.world.observe(self.pane)
        self.assertEqual(self.store.asks['%1']['back_at'], self.clock.now)
        self.assertEqual(len(self.store.waiting()), 1)
        self.clock.now += 24 * 3600 - 1
        self.world.observe(self.pane)
        self.log.record.assert_not_called()
        self.clock.now += 1
        self.world.observe(self.pane)
        self.assertEqual(self.store.later_asks()[0]['id'], snoozed['id'])

    def test_back_audits_the_rule_move_and_protects_this_occurrence(self):
        ask_id = self.start_reply()['id']
        self.clock.now += 25 * 3600
        self.world.observe(self.pane)
        move = self.log.entries[0]
        self.assertIs(self.store.act('%1', 't1', 'back', 'old'), False)
        self.assertIsNone(self.store.act('%1', 't1', 'back', ask_id, move['id'])['later'])
        self.log.record.assert_called_with(
            'auto.undo', 'Put an ask back in the queue', actor=self.log.capture_actor.return_value,
            pane='%1', thread='t1', ask=ask_id, entry=move['id'], rule='Stale ask')
        self.assertTrue(self.store.asks['%1']['stay'])
        self.clock.now += 2 * 86400
        self.world.observe(self.pane)
        self.store.act('%1', 't1', 'back', ask_id)
        self.assertEqual(self.store.waiting()[0]['id'], ask_id)
        self.assertEqual(self.log.record.call_count, 2)

    def test_back_defers_audit_when_the_log_cannot_be_read(self):
        ask_id = self.start_reply()['id']
        self.clock.now += 25 * 3600
        self.world.observe(self.pane)
        move, = self.log.entries
        with mock.patch.object(self.log, 'query', side_effect=OSError('unreadable')), \
                mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertIsNone(self.store.act('%1', 't1', 'back', ask_id, move['id'])['later'])
        self.assertEqual(self.log.entries, [move])
        self.assertIn(move['id'], self.store.undos)
        self.clock.now += attention.STALE_RETRY
        self.world.observe(self.pane)
        self.assertEqual(self.log.entries[-1]['detail']['entry'], move['id'])
        self.assertEqual(self.store.undos, {})

    def test_new_yes_replaces_the_later_occurrence_and_same_turn_keeps_it(self):
        original = self.start_reply()
        self.clock.now += 25 * 3600
        self.world.observe(self.pane)
        moved = self.store.ask('%1', 't1')
        self.world.turn('%1', 'Next: Choose?\nNeeds you: yes', 20, turn_id='%1:10')
        self.world.observe(self.pane)
        self.assertEqual(self.store.ask('%1', 't1'), moved)
        current = self.start_reply('Next: Choose again?', 30)
        self.assertNotEqual(current['id'], original['id'])
        self.assertEqual((current['since'], current['asked_at'], current['later']),
                         (original['since'], self.clock.now, None))
        self.assertFalse(self.store.asks['%1']['stay'])
        self.assertIsNone(self.store.asks['%1']['back_at'])
        self.assertEqual(self.store.waiting(), [current])
        self.store.act('%1', 't1', 'later', current['id'])
        self.world.turn('%1', 'Done.\nNeeds you: no', 40)
        self.world.observe(self.pane)
        self.assertIsNone(self.store.ask('%1', 't1'))

    def test_new_finish_replaces_later_reply_without_turn_id(self):
        self.world.turn('%1', 'Previous reply', 10, turn_id=None)
        self.world.observe(self.pane)
        for finished, via_rule in ((20, True), (30, False)):
            with self.subTest(finished=finished):
                self.world.turn('%1', 'Next: Choose?\nNeeds you: yes', finished, turn_id=None)
                self.world.observe(self.pane)
                original = self.store.ask('%1', 't1')
                if via_rule:
                    self.clock.now += 25 * 3600
                    self.world.observe(self.pane)
                else:
                    self.store.act('%1', 't1', 'later', original['id'])
                self.assertEqual(self.store.later_asks()[0]['id'], original['id'])

                self.clock.now += 60
                self.world.turn('%1', 'Next: Choose?\nNeeds you: yes', finished + 1, turn_id=None)
                self.world.observe(self.pane)
                current = self.store.ask('%1', 't1')
                self.assertNotEqual(current['id'], original['id'])
                self.assertEqual(current['asked_at'], self.clock.now)
                self.assertEqual(self.store.asks['%1']['occ'], finished + 1)
                self.assertEqual(self.store.waiting(), [current])
                self.assertEqual(self.store.later_asks(), [])

    def test_live_prompt_replaces_a_later_reply(self):
        for by in ('rule', 'you'):
            with self.subTest(by=by):
                original = self.start_reply(at=self.clock.now)
                if by == 'rule':
                    self.clock.now += 25 * 3600
                    self.world.observe(self.pane)
                else:
                    self.store.act('%1', 't1', 'later', original['id'])
                self.assertEqual(self.store.later_asks()[0]['later']['by'], by)
                self.world.status['%1'] = APPROVAL
                self.world.observe(self.pane)
                prompt, = self.store.waiting()
                self.assertEqual(prompt['kind'], 'approval')
                self.assertNotEqual(prompt['id'], original['id'])
                self.assertEqual(self.store.later_asks(), [])
        move, = self.store.automation_log()['entries']
        self.assertIsNone(move['undo'])

    def test_prompt_changes_keep_the_same_occurrence(self):
        self.world.status['%1'] = APPROVAL
        self.world.observe(self.pane)
        first = self.store.ask('%1', 't1')
        self.world.status['%1'] = {'state': 'Approval', 'approval': {'text': 'Run the tests?'}}
        self.clock.now += 60
        self.world.observe(self.pane)
        current = self.store.ask('%1', 't1')
        self.assertNotEqual(first['next'], current['next'])
        self.assertEqual((current['id'], current['asked_at']), (first['id'], first['asked_at']))

    def test_failed_record_uses_ten_minute_backoff_and_warns_once(self):
        ask_id = self.start_reply()['id']
        self.clock.now += 25 * 3600
        self.log.fail.add('auto.stale_ask')
        start = self.clock.now
        with mock.patch('sys.stderr', new_callable=io.StringIO) as stderr:
            for offset, calls in ((0, 1), (60, 1), (599, 1), (600, 2)):
                self.clock.now = start + offset
                self.world.observe(self.pane)
                self.assertEqual(self.log.record.call_count, calls, offset)
        lines = stderr.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(ask_id, lines[0])
        self.assertEqual(self.store.waiting()[0]['id'], ask_id)
        self.log.fail.clear()
        self.clock.now += 600
        self.world.observe(self.pane)
        self.assertEqual(self.store.later_asks()[0]['id'], ask_id)

    def test_move_holds_the_state_lock_through_audit_and_save(self):
        original = self.start_reply()
        self.clock.now += 25 * 3600
        def record(*args, **kwargs):
            self.assertTrue(self.store.lock.locked())
            self.assertIsNone(self.store.asks['%1'].get('later'))
            return self.log._record(*args, **kwargs)
        self.log.record.side_effect = record
        save = self.store._save
        def save_locked(now):
            self.assertTrue(self.store.lock.locked())
            self.assertEqual(self.store.asks['%1']['later']['entry'], self.log.entries[0]['id'])
            return save(now)
        with mock.patch.object(self.store, '_save', side_effect=save_locked):
            self.world.observe(self.pane)
        self.assertEqual(self.store.later_asks()[0]['id'], original['id'])

    def test_failed_move_save_rolls_back_and_reuses_audit_after_reload(self):
        original = self.start_reply()
        self.clock.now += 25 * 3600
        with mock.patch.object(attention.os, 'replace', side_effect=OSError('denied')), mock.patch('sys.stderr', new_callable=io.StringIO):
            self.world.observe(self.pane)
        first, = self.log.entries
        with self.subTest('memory and backoff'):
            self.assertEqual(self.store.ask('%1', 't1'), original)
            self.log.query.reset_mock()
            self.clock.now += 599
            self.world.observe(self.pane)
            self.log.query.assert_not_called()
            self.assertEqual(self.store.ask('%1', 't1'), original)
        with self.subTest('reload'):
            self.store = self.world.store = attention.Attention(self.path, self.clock, log=self.log)
            self.world.observe(self.pane)
            self.assertEqual(self.log.entries, [first])
            self.assertEqual(self.store.later_asks()[0]['later']['entry'], first['id'])

    def test_failed_move_does_not_count_until_its_audit_row_is_reused(self):
        self.start_reply()
        self.clock.now += 25 * 3600
        with mock.patch.object(attention.os, 'replace', side_effect=OSError('denied')), mock.patch('sys.stderr', new_callable=io.StringIO):
            self.world.observe(self.pane)
        first, = self.log.entries
        self.assertEqual(self.store.handled_today(), 0)
        log = self.store.automation_log()
        self.assertEqual(log['handled_today'], 0)
        self.assertEqual(log['entries'], [dict(first, failed=True, undone=False, undo=None)])

        self.clock.now += attention.STALE_RETRY
        self.world.observe(self.pane)
        self.assertEqual(self.store.handled_today(), 1)
        log = self.store.automation_log()
        self.assertEqual(log['handled_today'], 1)
        self.assertEqual(log['entries'][0]['undo']['entry'], first['id'])
        self.assertFalse(log['entries'][0].get('failed', False))
        self.assertEqual(self.log.entries, [first])

    def test_load_recovers_the_saved_move_id_for_existing_rule_later_asks(self):
        self.start_reply()
        self.clock.now += 25 * 3600
        self.world.observe(self.pane)
        move, = self.log.entries
        self.world.observe()
        saved = json.loads(self.path.read_text())
        saved['parked']['t1'].pop('moved', None)
        self.path.write_text(json.dumps(saved))

        self.store = attention.Attention(self.path, self.clock, log=self.log)
        self.assertEqual(self.store.handled_today(), 1)
        self.assertEqual(self.store.automation_log()['entries'], [dict(move, undone=False, undo=None)])
        self.assertEqual(self.store.parked['t1']['moved'], [move['id']])

    def test_legacy_live_and_parked_ids_are_repaired_and_saved(self):
        live = self.start_reply()
        self.world.turn('%2', 'Next: Choose?\nNeeds you: yes', 10)
        self.world.observe(self.pane, entry('%2', 't2'))
        self.world.observe(self.pane)
        data = json.loads(self.path.read_text())
        data['asks']['%1'].pop('id')
        data['parked']['t2']['id'] = 'invalid'
        self.path.write_text(json.dumps(data))
        self.store = self.world.store = attention.Attention(self.path, self.clock, log=self.log)
        self.assertTrue(self.world.observe(self.pane))
        self.assertNotEqual(self.store.asks['%1']['id'], live['id'])
        for ask in (self.store.asks['%1'], self.store.parked['t2']):
            self.assertRegex(ask['id'], r'^[0-9a-f]{12}$')
            self.assertEqual(ask['asked_at'], ask['since'])
        again = attention.Attention(self.path, self.clock, log=self.log)
        self.assertEqual((again.asks, again.parked), (self.store.asks, self.store.parked))

    def test_user_later_and_back_have_no_audit_and_later_suppresses_the_ping(self):
        ask_id = self.start_reply('Urgent: Choose?')['id']
        self.store.act('%1', 't1', 'snooze', ask_id)
        moved = self.store.act('%1', 't1', 'later', ask_id)
        self.assertEqual(moved['later'], {'by': 'you', 'at': self.clock.now, 'entry': None})
        self.assertIsNone(moved['snoozed_until'])
        self.assertIsNone(self.store.asks['%1']['later']['entry'])
        self.clock.now += attention.URGENT_GRACE
        self.world.observe(self.pane)
        self.assertTrue(self.store.asks['%1']['pinged'])
        self.on_urgent.assert_not_called()
        self.assertIsNone(self.store.act('%1', 't1', 'back', ask_id)['later'])
        self.assertTrue(self.store.asks['%1']['stay'])
        self.store.act('%1', 't1', 'later', ask_id)
        self.assertIsNone(self.store.act('%1', 't1', 'snooze', ask_id)['later'])
        self.log.record.assert_not_called()


class TranscriptTurnTest(unittest.TestCase):
    fixtures = Path(__file__).parent / 'fixtures' / 'attention'

    def test_reply_and_turn_id_come_from_one_transcript_read(self):
        import server

        for agent, turn_id in (
                ('claude', '1f543b95-34b4-49c2-83ac-257609c6a380'),
                ('codex', '2026-11-08T08:30:12.000Z/msg_example'),
                ('antigravity', 3)):
            with self.subTest(agent=agent), mock.patch.object(server, 'notification_records', wraps=server.notification_records) as read:
                pane = entry(agent=agent, transcript=self.fixtures / f'{agent}.jsonl')
                self.assertEqual(server.notification_reply_turn(pane), ('Next: Deploy?\nNeeds you: yes', turn_id))
                read.assert_called_once_with(pane)

    def test_partial_record_is_read_again_after_restart_and_pane_move(self):
        import server

        def record(stamp, text):
            return json.dumps({'timestamp': stamp, 'type': 'response_item', 'payload': {
                'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                'content': [{'type': 'output_text', 'text': text}]}}) + '\n'

        old = record('2026-11-08T08:30:12.000Z', 'Next: Deploy?\nNeeds you: yes')
        new = record('2026-11-08T09:00:00.000Z', 'Next: Merge?\nNeeds you: yes')
        for pane_id in ('%1', '%8'):
            with self.subTest(pane=pane_id), tempfile.TemporaryDirectory() as folder:
                path, transcript = Path(folder) / 'attention.json', Path(folder) / 'rollout.jsonl'
                transcript.write_text(old)
                store = attention.Attention(path, Clock())
                pane = entry('%1', agent='codex', transcript=transcript)
                status = lambda e: {'state': 'Idle'}
                finished = lambda e: None
                with mock.patch.object(server, 'timeline', return_value={'since': None, 'finished': None}):
                    store.observe([pane], status, server.notification_reply_turn, finished, server.notification_version)
                    store.act('%1', 't1', 'handled')
                    store = attention.Attention(path, Clock())  # restart
                    pane = entry(pane_id, agent='codex', transcript=transcript)
                    transcript.write_text(old + new[:40])  # the new record is still being written
                    store.observe([pane], status, server.notification_reply_turn, finished, server.notification_version)
                    self.assertEqual(store.waiting(), [])
                    transcript.write_text(old + new)
                    store.observe([pane], status, server.notification_reply_turn, finished, server.notification_version)
                self.assertEqual([ask['next'] for ask in store.waiting()], ['Merge?'])

    def test_codex_timestamp_without_payload_id_and_antigravity_step_zero(self):
        import server

        for agent, expected in (('codex', ('I will check.', '2026-11-08T08:30:11.000Z')),
                                ('antigravity', ('Checking.', 0))):
            with self.subTest(agent=agent):
                pane = entry(agent=agent, transcript=self.fixtures / f'{agent}.jsonl')
                self.assertEqual(server.notification_reply_turn(pane, server.notification_records(pane)[:1]), expected)


class RouteTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / 'a.json'
        self.clock = Clock(datetime(2026, 11, 21, 11, tzinfo=tether_zone.zone()).timestamp())
        self.log = FakeLog(self.clock)
        self.store = attention.Attention(self.path, self.clock, log=self.log)
        self.store.note_reply('%1', 't1', 'Next: a.\nNeeds you: yes', 'first')
        self.panes = {'%1': entry()}

    def tearDown(self):
        self.dir.cleanup()

    def choose(self, pane):
        if pane not in self.panes:
            raise ValueError('gone')
        return self.panes[pane]

    def post(self, action, body):
        handler = Handler(f'{attention.PREFIX}/{action}')
        attention.serve(handler, body, self.choose, self.store)
        return handler.sent

    def get(self, suffix=''):
        import server
        handler = object.__new__(server.Handler)
        handler.path = attention.PREFIX + suffix
        handler.command = 'GET'
        handler.deny = lambda: False
        handler.respond = mock.Mock()
        with mock.patch.object(attention, 'STORE', self.store):
            handler.do_GET()
        return handler.respond.call_args.args

    def test_routes(self):
        self.assertTrue(attention.handles('/mobile/api/attention'))
        self.assertTrue(attention.handles('/mobile/api/attention/snooze'))
        self.assertFalse(attention.handles('/mobile/api/attention/other'))

    def test_ping_state_is_private_in_public_asks_and_api_responses(self):
        self.store.note_reply('%1', 't1', 'Urgent: Choose now?\nNeeds you: yes', 'urgent')
        ask = self.store.asks['%1']
        private = {'ping_due', 'pinged'}
        self.assertTrue(private <= ask.keys())
        handler = Handler(attention.PREFIX)
        with mock.patch.object(attention, 'STORE', self.store):
            attention.get(handler)
        status, body = handler.sent
        self.assertEqual(status, 200)
        self.assertEqual(len(body['asks']), 1)
        status, opened = self.post('opened', {'session': '%1', 'thread': 't1'})
        self.assertEqual(status, 200)
        for public in (self.store.public(ask), body['asks'][0], opened['ask']):
            self.assertTrue(public['urgent'])
            self.assertFalse(private & public.keys())

    def test_opened_snooze_and_handled(self):
        status, body = self.post('opened', {'session': '%1', 'thread': 't1'})
        self.assertEqual((status, body['ask']['opened'], body['waiting']), (200, True, 1))
        status, body = self.post('snooze', {'session': '%1', 'thread': 't1'})
        self.assertEqual((status, body['waiting']), (200, 0))
        status, body = self.post('handled', {'session': '%1', 'thread': 't1'})
        self.assertEqual((status, body), (200, {'ask': None, 'waiting': 0}))

    def test_stale_pair_is_409(self):
        self.assertEqual(self.post('handled', {'session': '%1', 'thread': 'old'})[0], 409)
        self.assertEqual(self.post('handled', {'session': '%9', 'thread': 't1'})[0], 409)
        self.panes['%1'] = entry(thread='t2')  # the tab moved on, but the page still sends t2 for an old ask
        self.assertEqual(self.post('handled', {'session': '%1', 'thread': 't2'})[0], 409)
        self.assertIsNotNone(self.store.ask('%1', 't1'))

    def test_bad_input_is_400(self):
        self.assertEqual(self.post('handled', {'session': 'x', 'thread': 't1'})[0], 400)
        self.assertEqual(self.post('digest', {'enabled': 'yes', 'hour': 9})[0], 400)
        self.assertEqual(self.post('digest', {'enabled': True, 'hour': 7}), (200, {'digest': {'enabled': True, 'hour': 7}}))

    def test_rules_route_validates_persists_and_audits_the_change(self):
        self.assertTrue(attention.handles(attention.PREFIX + '/rules'))
        self.assertEqual(self.get()[1]['rules'], {'stale': True})
        for bad in (None, 'false', 0, 1, {}):
            self.assertEqual(self.post('rules', {'stale': bad})[0], 400)
        self.assertEqual(self.post('rules', {'stale': False}), (200, {'rules': {'stale': False}}))
        self.assertEqual(self.post('rules', {'stale': False}), (200, {'rules': {'stale': False}}))
        self.log.record.assert_called_once_with('setting.automation', 'Changed the stale ask rule', old=True, new=False)
        self.assertEqual(attention.Attention(self.path, self.clock, log=self.log).rules, {'stale': False})
        self.path.write_text(json.dumps({'rules': {'stale': 0}}))
        self.assertEqual(attention.Attention(self.path, self.clock, log=self.log).rules, {'stale': True})

    def test_failed_rules_save_returns_503_without_changing_rules_or_audit(self):
        with mock.patch.object(attention.os, 'replace', side_effect=OSError('denied')):
            self.assertEqual(self.post('rules', {'stale': False}),
                             (503, {'error': 'Could not save. Try again.'}))
        self.assertEqual(self.get()[1]['rules'], {'stale': True})
        self.log.record.assert_not_called()

    def test_failed_other_user_writes_return_503_without_changing_state(self):
        self.panes['%2'] = entry('%2', 't2')
        self.store.observe(self.panes.values(), lambda e: APPROVAL if e['id'] == '%2' else {'state': 'Working'}, None)
        self.store.turns['expired'] = {'turn': 'old', 'history': ['old'], 'at': self.clock.now - attention.RETENTION - 1}
        before = json.dumps([self.store.asks, self.store.seen, self.store.digest, self.store.turns], sort_keys=True)
        target = {'session': '%1', 'thread': 't1'}
        for action, body in (
                ('snooze', target), ('later', target), ('opened', target),
                ('handled', target), ('handled', {'session': '%2', 'thread': 't2'}),
                ('digest', {'enabled': True, 'hour': 7})):
            with self.subTest(action=action, body=body):
                with mock.patch.object(attention.os, 'replace', side_effect=OSError('denied')):
                    self.assertEqual(self.post(action, body), (503, {'error': 'Could not save. Try again.'}))
                self.assertEqual(json.dumps([self.store.asks, self.store.seen, self.store.digest, self.store.turns], sort_keys=True), before)

    def test_ask_route_rejects_stale_ids_and_returns_saved_undo(self):
        body = {'session': '%1', 'thread': 't1', 'ask': self.store.ask('%1', 't1')['id']}
        self.clock.now += 25 * 3600
        self.store.observe([entry()], lambda e: {'state': 'Idle'}, lambda e: ('Next: a.\nNeeds you: yes', 'first'))
        self.log.fail.add('auto.undo')
        self.assertEqual(self.post('back', dict(body, ask=123))[0], 400)
        self.assertEqual(self.post('back', dict(body, entry=123))[0], 400)
        self.assertEqual(self.post('back', dict(body, ask='stale')),
                         (409, {'error': 'This ask changed. Reload and try again.'}))
        self.assertEqual(self.post('back', body), (409, {'error': 'This ask changed. Reload and try again.'}))
        body['entry'] = self.log.entries[0]['id']
        with mock.patch('sys.stderr', new_callable=io.StringIO):
            status, payload = self.post('back', body)
        self.assertEqual(status, 200)
        self.assertEqual(payload['ask'], self.store.ask('%1', 't1'))
        self.assertEqual(self.store.later_asks(), [])
        self.assertEqual(self.post('back', body), (409, {'error': 'This ask changed. Reload and try again.'}))
        self.store.clear('%1', 't1')
        self.assertEqual(self.post('back', body), (409, {'error': 'This ask changed. Reload and try again.'}))

    def move_reply(self):
        self.store.observe([entry()], lambda e: {'state': 'Idle'}, lambda e: ('Next: a.\nNeeds you: yes', 'first'))

    def test_back_rejects_a_previous_move_of_the_same_ask(self):
        body = {'session': '%1', 'thread': 't1', 'ask': self.store.ask('%1', 't1')['id']}
        self.clock.now += 25 * 3600
        self.move_reply()
        first, = self.log.entries
        self.assertEqual(self.post('snooze', body)[0], 200)
        snoozed = self.store.ask('%1', 't1')
        self.assertEqual(self.store.asks['%1']['moved'], [first['id']])
        self.assertEqual(self.post('back', dict(body, entry=first['id'])),
                         (409, {'error': 'This ask changed. Reload and try again.'}))
        self.assertEqual(self.store.ask('%1', 't1'), snoozed)
        self.clock.now += attention.SNOOZE
        self.move_reply()
        self.clock.now += attention.STALE
        self.move_reply()
        _, second = self.log.entries
        self.assertEqual(second['detail']['ask'], body['ask'])
        before = self.store.ask('%1', 't1')
        for stale_entry in (first['id'], 'other-move'):
            with self.subTest(entry=stale_entry):
                self.assertEqual(self.post('back', dict(body, entry=stale_entry)),
                                 (409, {'error': 'This ask changed. Reload and try again.'}))
                self.assertEqual(self.store.ask('%1', 't1'), before)
        self.assertEqual(self.log.entries, [first, second])
        self.assertEqual(self.post('back', dict(body, entry=second['id']))[0], 200)
        self.assertEqual(self.store.asks['%1']['moved'], [first['id'], second['id']])
        # Both moves took effect: neither row reads as failed, and only the second one is undone.
        rows = {row['id']: row for row in self.store.automation_log()['entries'] if row['kind'] == 'auto.stale_ask'}
        self.assertNotIn('failed', rows[first['id']])
        self.assertFalse(rows[first['id']]['undone'])
        self.assertTrue(rows[second['id']]['undone'])

    def test_back_holds_the_state_lock_through_save_and_audit(self):
        self.clock.now += 25 * 3600
        self.move_reply()
        move, = self.log.entries
        def record(*args, **kwargs):
            self.assertTrue(self.store.lock.locked())  # Snooze and Later take this same lock.
            self.assertIsNone(self.store.asks['%1']['later'])
            saved = json.loads(self.path.read_text())
            self.assertTrue(saved['asks']['%1']['stay'])
            self.assertIn(move['id'], saved['undos'])
            return self.log._record(*args, **kwargs)
        self.log.record.side_effect = record
        save = self.store._save
        pending = []
        def save_locked(now):
            self.assertTrue(self.store.lock.locked())
            self.assertTrue(self.store.asks['%1']['stay'])
            pending.append(set(self.store.undos))
            return save(now)
        with mock.patch.object(self.store, '_save', side_effect=save_locked):
            self.assertEqual(self.post('back', {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask'],
                                                'entry': move['id']})[0], 200)
        self.assertTrue(self.store.asks['%1']['stay'])
        self.assertEqual(pending, [{move['id']}, set()])
        self.assertEqual(json.loads(self.path.read_text())['undos'], {})

    def test_failed_undo_save_keeps_later_and_the_log_row_undoable(self):
        self.clock.now += 25 * 3600
        self.move_reply()
        move, = self.log.entries
        target = {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask'], 'entry': move['id']}
        before = self.store.asks['%1'].copy()
        with mock.patch.object(attention.os, 'replace', side_effect=OSError('denied')):
            status, body = self.post('back', target)
        with self.subTest('route and state'):
            self.assertEqual((status, body), (503, {'error': 'Could not save. Try again.'}))
            self.assertEqual(self.store.asks['%1'], before)
            self.assertEqual(self.store.undos, {})
            saved = json.loads(self.path.read_text())
            self.assertEqual(saved['asks']['%1'], before)
            self.assertEqual(saved['undos'], {})
        with self.subTest('audit and count'):
            self.assertEqual([row['kind'] for row in self.log.entries], ['auto.stale_ask'])  # no Undo line
            _, log = self.get('/log')
            row = next(row for row in log['entries'] if row['id'] == move['id'])
            self.assertFalse(row['undone'])
            self.assertEqual(row['undo'], target)
            self.assertEqual(log['handled_today'], 1)
            self.assertEqual(self.get()[1]['handled_today'], 1)
        self.assertEqual(self.post('back', target)[0], 200)
        self.assertEqual(self.get()[1]['handled_today'], 0)

    def test_failed_undo_then_snooze_or_later_keeps_the_move_counted(self):
        for action in ('snooze', 'later'):
            with self.subTest(action=action):
                self.tearDown(); self.setUp()
                self.clock.now += 25 * 3600
                self.move_reply()
                move, = self.log.entries
                target = {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask'], 'entry': move['id']}
                with mock.patch.object(attention.os, 'replace', side_effect=OSError('denied')):
                    self.assertEqual(self.post('back', target)[0], 503)
                body = {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask']}
                self.assertEqual(self.post(action, body)[0], 200)
                _, log = self.get('/log')
                row = next(row for row in log['entries'] if row['id'] == move['id'])
                self.assertFalse(row['undone'])
                self.assertEqual(log['handled_today'], 1)
                self.assertEqual(self.get()[1]['handled_today'], 1)

    def test_undo_log_failure_retries_at_the_deadline_and_stops_polling(self):
        self.clock.now += 25 * 3600
        self.move_reply()
        move, = self.log.entries
        target = {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask'], 'entry': move['id']}
        self.log.fail.add('auto.undo')
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            status, body = self.post('back', target)
        self.assertEqual(status, 200)
        self.assertIsNone(body['ask']['later'])
        self.assertEqual(self.store.later_asks(), [])
        self.assertIn(move['id'], err.getvalue())
        saved = json.loads(self.path.read_text())
        self.assertIsNone(saved['asks']['%1']['later'])
        undo = {'at': self.clock.now, 'pane': '%1', 'thread': 't1', 'ask': target['ask'],
                'actor': self.log.capture_actor.return_value}
        self.assertEqual(self.store.undos, {move['id']: undo})
        self.assertEqual(saved['undos'], self.store.undos)
        self.assertEqual(self.get()[1]['handled_today'], 0)
        _, log = self.get('/log')
        self.assertEqual(log['handled_today'], 0)
        self.assertEqual(log['entries'], [dict(move, undone=True, undo=None)])
        self.log.fail.clear()
        self.log.query.reset_mock()
        self.log.record.reset_mock()
        self.clock.now += attention.STALE_RETRY - 1
        self.move_reply()
        self.log.query.assert_not_called()
        self.log.record.assert_not_called()
        self.clock.now += 1
        self.move_reply()
        self.log.query.assert_called_once_with(kinds=['auto.undo'], since=undo['at'] - attention.AUTOMATION_HISTORY, limit=100)
        self.assertEqual([row['kind'] for row in self.log.entries], ['auto.stale_ask', 'auto.undo'])
        self.assertEqual(self.store.undos, {})
        self.assertEqual(json.loads(self.path.read_text())['undos'], {})
        self.log.query.reset_mock()
        self.move_reply()
        self.log.query.assert_not_called()

    def test_saved_undo_is_visible_on_reload_and_audited_on_the_first_tick(self):
        self.clock.now += 25 * 3600
        self.move_reply()
        move, = self.log.entries
        target = {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask'], 'entry': move['id']}
        actor = {'source': 'web', 'device': 'Original browser'}
        del self.log.capture_actor
        with mock.patch.object(self.log, 'record', side_effect=OSError('unwritable')), \
                mock.patch.object(attention.audit, 'capture_actor', return_value=actor), \
                mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(self.post('back', target)[0], 200)
        self.store = attention.Attention(self.path, self.clock, log=self.log)
        self.assertEqual(self.get()[1]['handled_today'], 0)
        self.assertEqual(self.get('/log')[1]['entries'], [dict(move, undone=True, undo=None)])
        self.assertEqual(self.log.entries, [move])
        self.move_reply()
        original, undo = self.log.entries
        self.assertEqual(original, move)
        self.assertEqual((undo['kind'], undo['actor'], undo['detail']['entry']), ('auto.undo', actor, move['id']))
        self.assertEqual(self.store.undos, {})
        self.assertEqual(json.loads(self.path.read_text())['undos'], {})

    def test_reload_deduplicates_an_undo_when_the_outbox_clear_save_fails(self):
        self.clock.now += 25 * 3600
        self.move_reply()
        move, = self.log.entries
        target = {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask'], 'entry': move['id']}
        save = self.store._save
        with mock.patch.object(self.store, '_save', side_effect=lambda now: save(now) if len(self.log.entries) == 1 else False):
            self.assertEqual(self.post('back', target)[0], 200)
        _, undo = self.log.entries
        self.assertEqual(undo['detail']['entry'], move['id'])
        self.assertIn(move['id'], json.loads(self.path.read_text())['undos'])
        for i in range(100):
            self.log._record('auto.undo', 'Unrelated Undo', entry=f'other-{i}')
        self.store = attention.Attention(self.path, self.clock, log=self.log)
        self.log.query.reset_mock()
        self.log.record.reset_mock()
        self.move_reply()
        self.log.record.assert_not_called()
        filters = {'kinds': ['auto.undo'], 'since': undo['at'] - attention.AUTOMATION_HISTORY, 'limit': 100}
        self.assertEqual(self.log.query.call_args_list, [mock.call(**filters), mock.call(**filters, before='0002')])
        self.assertEqual(self.store.undos, {})
        self.assertEqual(json.loads(self.path.read_text())['undos'], {})

    def undo_with_pending_line(self, at):
        self.clock.now = at
        self.move_reply()
        move, = self.log.entries
        target = {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask'], 'entry': move['id']}
        self.log.fail.add('auto.undo')
        with mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(self.post('back', target)[0], 200)
        self.log.fail.clear()
        return move

    def test_undo_dated_before_midnight_counts_the_same_on_home_and_log(self):
        midnight = datetime(2026, 11, 23, tzinfo=tether_zone.zone()).timestamp()
        move = self.undo_with_pending_line(midnight + 10)
        self.clock.now = midnight - 10                     # the clock steps back across midnight
        self.store._failed_undos.clear()
        self.move_reply()
        self.assertEqual([row['kind'] for row in self.log.entries], ['auto.stale_ask', 'auto.undo'])
        self.assertLess(self.log.entries[1]['at'], midnight)
        self.clock.now = midnight + 30
        _, log = self.get('/log')
        self.assertTrue(next(row for row in log['entries'] if row['id'] == move['id'])['undone'])
        self.assertEqual((self.get()[1]['handled_today'], log['handled_today']), (0, 0))

    def test_reload_finds_an_undo_line_dated_before_its_outbox_item(self):
        self.undo_with_pending_line(self.clock.now + 25 * 3600)
        self.clock.now -= 20                               # the line is dated before its outbox item
        self.store._failed_undos.clear()
        save = self.store._save
        with mock.patch.object(self.store, '_save', side_effect=lambda now: save(now) if len(self.log.entries) == 1 else False):
            self.move_reply()
        self.assertEqual(len(self.log.entries), 2)
        self.assertTrue(json.loads(self.path.read_text())['undos'])
        self.store = attention.Attention(self.path, self.clock, log=self.log)
        self.clock.now += 20
        self.move_reply()
        self.assertEqual([row['kind'] for row in self.log.entries], ['auto.stale_ask', 'auto.undo'])
        self.assertEqual(self.store.undos, {})

    def test_outbox_load_filters_invalid_items_and_prunes_expired_undos(self):
        now = self.clock.now
        pending = {'at': now - attention.AUTOMATION_HISTORY, 'pane': '%1', 'thread': 't1', 'ask': 'ask',
                   'actor': {'source': 'web'}}
        undos = {'pending': pending, 'expired': dict(pending, at=pending['at'] - 1), 'invalid': []}
        undos.update({key: dict(pending, **{key: None}) for key in pending})
        self.path.write_text(json.dumps({'undos': undos}))
        self.store = attention.Attention(self.path, self.clock, log=self.log)
        self.assertEqual(set(self.store.undos), {'pending', 'expired'})
        self.move_reply()
        undo, = self.log.entries
        self.assertEqual((undo['kind'], undo['detail']['entry']), ('auto.undo', 'pending'))
        self.assertEqual(json.loads(self.path.read_text())['undos'], {})

    def test_failed_undo_save_keeps_parked_move_counted_until_tab_returns(self):
        self.clock.now += 25 * 3600
        self.move_reply()
        move, = self.log.entries
        target = {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask'], 'entry': move['id']}
        with mock.patch.object(attention.os, 'replace', side_effect=OSError('denied')):
            self.assertEqual(self.post('back', target)[0], 503)
        self.panes.clear()
        self.store.observe([], None, None)
        self.assertEqual(self.store.parked['t1']['later']['entry'], move['id'])
        self.assertEqual(self.get()[1]['handled_today'], 1)
        _, log = self.get('/log')
        self.assertEqual(log['handled_today'], 1)
        self.assertEqual(log['entries'][-1], dict(move, undone=False, undo=None))
        self.assertEqual(self.post('back', target)[0], 409)

        self.panes['%2'] = entry('%2')
        self.store.observe([self.panes['%2']], lambda e: {'state': 'Idle'}, lambda e: ('', None))
        _, log = self.get('/log')
        self.assertEqual(log['entries'][-1]['undo'], dict(target, session='%2'))

    def test_log_and_count_reads_each_take_one_snapshot_during_undo(self):
        self.clock.now += 25 * 3600
        for read in ('/log', ''):
            with self.subTest(read=read):
                self.store.note_reply('%1', 't1', 'Needs you: yes', read + ' turn', self.clock.now - 25 * 3600)
                self.store.observe([entry()], lambda e: {'state': 'Idle'}, lambda e: ('Needs you: yes', read + ' turn'),
                                   version_of=lambda e: read)
                move = self.log.entries[-1]
                target = {'session': '%1', 'thread': 't1', 'ask': move['detail']['ask'], 'entry': move['id']}
                started = threading.Event()
                results = []

                def undo():
                    started.set()
                    results.append(self.post('back', target))

                worker = threading.Thread(target=undo, daemon=True)

                def query(**filters):
                    page = self.log._query(**filters)
                    if filters['kinds'] == ['auto.undo']:
                        return page
                    worker.start()
                    self.assertTrue(started.wait(1))
                    worker.join(0.05)
                    self.assertTrue(worker.is_alive(), 'Undo ran between the audit read and the state read')
                    return page

                self.log.query.side_effect = query
                try:
                    status, log = self.get(read)
                    self.assertEqual((status, log['handled_today']), (200, 1))
                    if read:
                        self.assertEqual(log['entries'][0], dict(move, undone=False, undo=target))
                finally:
                    self.log.query.side_effect = self.log._query
                    if worker.ident is not None:
                        worker.join(1)
                self.assertFalse(worker.is_alive())
                self.assertEqual([status for status, _ in results], [200])
                self.assertEqual(self.get()[1]['handled_today'], 0)

    def test_get_log_adds_undo_targets_and_counts_moves_since_local_midnight(self):
        today = self.clock.now
        midnight = datetime(2026, 11, 21, tzinfo=tether_zone.zone()).timestamp()
        ask = self.store.ask('%1', 't1')
        self.clock.now = today - 8 * 86400
        self.log.record('auto.stale_ask', 'Outside the window')
        self.clock.now = midnight - 1
        yesterday = self.log.record('auto.stale_ask', 'Yesterday')
        self.clock.now = midnight
        formerly_current = self.log.record('auto.stale_ask', 'Move from prior view', ask=ask['id'])
        self.clock.now = today
        undone = self.log.record('auto.stale_ask', 'Undone move')
        self.log.record('auto.undo', 'Undo', entry=undone['id'])
        self.clock.now += 2
        current = self.log.record('auto.stale_ask', 'Current move', ask=ask['id'], pane='%9')
        self.store.asks['%1']['later'] = {'by': 'rule', 'at': self.clock.now, 'entry': current['id']}
        self.store.asks['%1']['moved'] = [current['id']]

        status, log = self.get('/log?view=automation')
        self.assertEqual(status, 200)
        self.log.query.assert_called_once_with(kinds=['automation'], since=self.clock.now - 7 * 86400, limit=100)
        self.assertEqual(log['handled_today'], 1)
        self.assertEqual(log['entries'][0]['undo'], {'session': '%1', 'thread': 't1', 'ask': ask['id'], 'entry': current['id']})
        self.assertFalse(log['entries'][0]['undone'])
        self.assertNotIn('undo', current)
        rows = {row['id']: row for row in log['entries']}
        self.assertEqual(len(rows), 5)
        self.assertTrue(rows[undone['id']]['undone'])
        self.assertTrue(rows[formerly_current['id']]['failed'])
        for row in (undone, formerly_current, yesterday):
            self.assertIsNone(rows[row['id']]['undo'])
        status, queue = self.get()
        self.assertEqual(status, 200)
        self.assertEqual((queue['asks'], queue['later'], queue['handled_today']), ([], self.store.later_asks(), 1))

    def test_get_log_limits_rows_but_counts_all_moves_today(self):
        first = self.log.record('auto.stale_ask', 'First move')
        for _ in range(100):
            self.log.record('auto.stale_ask', 'Another move')
        self.log.record('auto.undo', 'Undo first move', entry=first['id'])
        status, log = self.get('/log')
        self.assertEqual(status, 200)
        self.assertEqual((len(log['entries']), log['handled_today']), (100, 100))
        self.assertEqual(self.get()[1]['handled_today'], 100)

    def test_log_read_failure_keeps_queue_and_settings_available(self):
        for failure in (OSError('unreadable'), {'error': 'unreadable'}):
            with self.subTest(failure=failure):
                self.log.query.side_effect = lambda **kw: failure
                if isinstance(failure, OSError):
                    self.log.query.side_effect = failure
                self.assertEqual(self.get('/log'), (500, {'error': 'Tether could not read the audit log.'}))
                self.assertEqual(self.get(), (200, {
                    'asks': self.store.waiting(), 'snoozed': 0, 'later': self.store.later_asks(),
                    'digest': self.store.digest_settings(), 'rules': dict(self.store.rules),
                    'handled_today': None, 'log_error': True,
                }))
                self.assertEqual(self.post('rules', {'stale': False}), (200, {'rules': {'stale': False}}))

    def test_log_today_start_is_tether_zone_midnight(self):
        zone = tether_zone.zone()
        for day, hour in ((21, 23), (22, 0)):
            with self.subTest(day=day, hour=hour):
                self.clock.now = datetime(2026, 11, day, hour, 15, tzinfo=zone).timestamp()
                status, log = self.get('/log')
                self.assertEqual(status, 200)
                self.assertEqual(log['today_start'], datetime(2026, 11, day, tzinfo=zone).timestamp())


class AnswerEndpointTest(unittest.TestCase):
    """Exercise POST dispatch with mocked writes; no sockets or terminals."""

    def setUp(self):
        import server
        self.server = server
        self.config = entry(writable=True)
        for target in ('choose', 'send_text', 'type_text', 'menu_choose', 'respond_approval', 'broadcast_message'):
            patcher = mock.patch.object(server, target)
            setattr(self, target, patcher.start())
            self.addCleanup(patcher.stop)
        self.choose.return_value = self.config
        patcher = mock.patch.object(server.attention.STORE, 'clear')
        self.clear = patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, path, **body):
        raw = json.dumps(dict(session='%1', thread='t1', **body)).encode()
        handler = object.__new__(self.server.Handler)
        handler.path = '/mobile/api/' + path
        handler.headers = {'Content-Length': str(len(raw)), 'Host': 'tether.test',
                           'Origin': 'https://tether.test', 'X-Codex-Mobile': '1'}
        handler.rfile = io.BytesIO(raw)
        handler.deny = lambda: False
        handler.respond = mock.Mock()
        handler.do_POST()
        return handler.respond.call_args.args[0]

    def test_message_clears_only_after_success(self):
        self.send_text.return_value = 'submitted'
        self.assertEqual(self.post('message', message='Use default'), 200)
        self.send_text.assert_called_once_with(self.config, 'Use default', user=True)
        self.clear.assert_called_once_with('%1', 't1')
        self.clear.reset_mock()
        self.send_text.side_effect = RuntimeError('refused')
        with mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(self.post('message', message='Use default'), 503)
        self.clear.assert_not_called()

    def test_type_clears_only_when_submitted(self):
        self.assertEqual(self.post('type', text='Default', enter=False), 409)  # B695: Claude types only a bound sign-in code
        self.clear.assert_not_called()
        self.assertEqual(self.post('type', text='Default', enter=True), 409)
        self.clear.assert_not_called()
        self.assertEqual(self.post('type', text='Default', enter=True, login_url='https://example.test/oauth'), 200)
        self.clear.assert_called_once_with('%1', 't1')

    def test_menu_preserves_the_free_text_answer_and_clears(self):
        revision = 'a' * 64
        self.assertEqual(self.post('menu', choice=1, answer='Default', revision=revision), 200)
        self.menu_choose.assert_called_once_with(self.config, 1, label=None, answer='Default', revision=revision)
        self.clear.assert_called_once_with('%1', 't1')

    def test_approval_preserves_optional_typed_feedback_and_clears(self):
        self.assertEqual(self.post('approval', action='approve'), 409)
        self.clear.assert_not_called()
        self.assertEqual(self.post('approval', approval='visible', action='approve'), 200)
        self.clear.assert_called_once_with('%1', 't1')
        self.clear.reset_mock()
        self.assertEqual(self.post('approval', approval='visible', action='reject', feedback='Use the safer plan'), 200)
        self.respond_approval.assert_called_with(self.config, 'visible', 'reject', choice=None, feedback='Use the safer plan',
                                                on_answer=mock.ANY)
        self.clear.assert_called_once_with('%1', 't1')

    def test_broadcast_only_clears_successful_sends(self):
        self.broadcast_message.return_value = {'results': [
            {'pane': '%1', 'result': 'sent'}, {'pane': '%2', 'result': 'sent_busy'},
            {'pane': '%3', 'result': 'skipped'}]}
        self.assertEqual(self.post('broadcast', message='Default'), 200)
        self.assertEqual(self.clear.call_args_list, [mock.call('%1'), mock.call('%2')])

    def test_teams_answer_clears_the_ask_only_when_delivered(self):
        """A Teams answer (B126) is your answer to the tab: the ask goes, as for an answer typed in Tether."""
        with tempfile.TemporaryDirectory() as folder:
            store = attention.Attention(Path(folder) / 'attention.json', Clock(), on_urgent=mock.Mock())
            item = {'pane': '%1', 'thread': 't1'}
            classify = lambda *_: {'action': 'answer'}
            with mock.patch.object(self.server.attention, 'STORE', store), mock.patch.object(self.server.broadcast, 'deliver') as deliver:
                for result, left in (('skipped', 1), ('failed', 1), ('sent', 0), ('sent_busy', 0)):
                    with self.subTest(result=result):
                        store.note_reply('%1', 't1', f'Pick a plan for {result}.\nNeeds you: yes', result)
                        self.assertEqual(len(store.waiting()), 1)
                        item['ask_id'] = store.ask('%1', 't1')['id']
                        deliver.return_value = {'results': [{'pane': '%1', 'name': 'work', 'result': result}]}
                        self.assertEqual(self.server.teams_answer('[Answer from Teams] B', item, classify=classify)['result'], result)
                        self.assertEqual(len(store.waiting()), left)
                # An answer for an earlier conversation of the pane leaves the new conversation's ask alone.
                store.note_reply('%1', 't2', 'Another one.\nNeeds you: yes', 'another')
                store.asks['%1']['thread'] = 't2'
                deliver.return_value = {'results': [{'pane': '%1', 'name': 'work', 'result': 'sent'}]}
                self.server.teams_answer('[Answer from Teams] B', item, classify=classify)
                self.assertEqual(len(store.waiting()), 1)

    def test_stale_conversation_does_not_send_or_clear(self):
        self.config['thread'] = 'new'
        self.assertEqual(self.post('message', message='Default'), 409)
        self.send_text.assert_not_called()
        self.clear.assert_not_called()

    def test_agent_message_and_broadcast_do_not_clear_ask(self):
        self.send_text.return_value = 'submitted'
        self.broadcast_message.return_value = {'results': [{'pane': '%1', 'result': 'sent'}]}
        cases = (
            ({'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%2'}, None, mock.Mock(return_value=None)),
            ({'X-Tether-Client': 'web'}, mock.Mock(), mock.Mock(return_value=(4321, '%2'))),
            ({'X-Tether-Client': 'web'}, mock.Mock(), mock.Mock(side_effect=self.server.caller_pane.Unknown)),
            ({'User-Agent': 'curl/8.0'}, mock.Mock(), mock.Mock(return_value=None)),
        )
        for headers, connection, locate in cases:
            for path, body in (('message', {'message': 'Check status'}), ('broadcast', {'message': 'Sync'})):
                with self.subTest(path=path, headers=headers), \
                        mock.patch.object(self.server.caller_pane, 'locate', locate):
                    self.clear.reset_mock()
                    self.send_text.reset_mock()
                    self.broadcast_message.reset_mock()
                    raw = json.dumps(dict(session='%1', thread='t1', **body)).encode()
                    handler = object.__new__(self.server.Handler)
                    handler.path = '/mobile/api/' + path
                    handler.client_address = ('127.0.0.1', 50123)
                    handler.connection = connection
                    handler.headers = {'Content-Length': str(len(raw)), 'Host': 'tether.test',
                                       'Origin': 'https://tether.test', 'X-Codex-Mobile': '1', **headers}
                    handler.rfile = io.BytesIO(raw)
                    handler.deny = lambda: False
                    handler.respond = mock.Mock()
                    handler.do_POST()
                    self.assertEqual(handler.respond.call_args.args[0], 200)
                    self.clear.assert_not_called()
                    if path == 'message':
                        self.assertIs(self.send_text.call_args.kwargs['user'], False)
                    else:
                        self.assertIs(self.broadcast_message.call_args.kwargs['user'], False)


class AgentDeliveryAttentionTest(unittest.TestCase):
    """B1405: an agent-triggered turn does not clear Mak's open Needs you reply ask."""

    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.clock = Clock()
        self.path = Path(self.folder) / 'attention.json'
        self.store = attention.Attention(self.path, self.clock, on_urgent=mock.Mock())
        self.world = World(self.store)

    def test_agent_turn_and_long_turn_keep_open_reply_ask_until_mak_answers(self):
        self.world.turn('%1', 'Next: pick a name.\nNeeds you: yes', 10)
        self.world.observe(entry())
        ask = self.store.ask('%1', 't1')
        self.assertIsNotNone(ask)

        # Agent delivery followed by a long turn (> AGENT_SEND_TTL) ending in Needs you: no.
        with self.store.agent_delivery('%1', 't1'):
            pass
        self.world.status['%1'] = {'state': 'Working'}
        self.world.observe(entry())
        # Survives a Tether restart while the agent turn is running.
        restarted = attention.Attention(self.path, self.clock, on_urgent=mock.Mock())
        world2 = World(restarted)
        self.clock.now += attention.AGENT_SEND_TTL + 120
        world2.turn('%1', 'Checked.\nNeeds you: no', 20)
        world2.observe(entry())
        self.assertEqual(restarted.ask('%1', 't1')['id'], ask['id'])

        # Then Mak answers in the terminal (no agent_delivery): the ask clears.
        world2.turn('%1', 'Done with Mak answer.\nNeeds you: no', 30)
        world2.observe(entry())
        self.assertIsNone(restarted.ask('%1', 't1'))

    def test_interrupted_agent_turn_drops_running_latch_so_mak_reply_clears_ask(self):
        # B1405 r1 A2: an agent turn that ends with no new reply (Stop/error) must drop running=True.
        self.world.turn('%1', 'Next: pick a name.\nNeeds you: yes', 10)
        self.world.observe(entry())
        ask = self.store.ask('%1', 't1')
        self.assertIsNotNone(ask)

        with self.store.agent_delivery('%1', 't1'):
            pass
        self.world.status['%1'] = {'state': 'Working'}
        self.world.observe(entry())
        self.assertTrue(self.store.asks['%1']['agent_send']['running'])

        # Agent turn stops / errors before writing a reply: first Idle sets ended_at and stops running.
        self.world.status['%1'] = {'state': 'Idle'}
        self.world.observe(entry())
        self.assertEqual(self.store.ask('%1', 't1')['id'], ask['id'])
        mark = self.store.asks['%1']['agent_send']
        self.assertFalse(mark['running'])
        self.assertEqual(mark['ended_at'], self.clock.now)

        # A later Working tick must not re-latch running once ended_at is set.
        self.world.status['%1'] = {'state': 'Working'}
        self.clock.now += 5
        self.world.observe(entry())
        self.assertFalse(self.store.asks['%1']['agent_send']['running'])

        # Once the end grace passes on Idle, the mark is dropped.
        self.world.status['%1'] = {'state': 'Idle'}
        self.clock.now += attention.AGENT_END_GRACE
        self.world.observe(entry())
        self.assertNotIn('agent_send', self.store.asks['%1'])

        # Even across a restart and hours later, Mak's terminal reply clears the ask.
        restarted = attention.Attention(self.path, self.clock, on_urgent=mock.Mock())
        world2 = World(restarted)
        self.clock.now += 3600
        world2.turn('%1', 'Done with Mak answer.\nNeeds you: no', 20)
        world2.observe(entry())
        self.assertIsNone(restarted.ask('%1', 't1'))

    def test_lagging_agent_reply_after_idle_keeps_open_reply_ask(self):
        # B1405 r2 B2: when the pane shows Idle before the agent's transcript flushes, the late reply still
        # counts as the agent's within AGENT_END_GRACE and leaves Mak's Needs you ask open.
        w = self.world
        w.turn('%1', 'Next: pick a name.\nNeeds you: yes', 10)
        version = {'%1': 1}
        obs = lambda: self.store.observe([entry()], lambda e: w.status.get(e['id']),
                                         lambda e: (w.reply.get(e['id']), w.turn_ids.get(e['id'])),
                                         lambda e: w.finished.get(e['id']), lambda e: version[e['id']])
        obs()
        ask = self.store.ask('%1', 't1')
        self.assertIsNotNone(ask)
        with self.store.agent_delivery('%1', 't1'):
            pass
        w.status['%1'] = {'state': 'Working'}
        obs()
        self.assertTrue(self.store.asks['%1']['agent_send']['running'])
        # First Idle tick: transcript still holds the old reply.
        w.status['%1'] = {'state': 'Idle'}
        w.finished['%1'] = 20
        self.clock.now += 1
        obs()
        self.assertFalse(self.store.asks['%1']['agent_send']['running'])
        self.assertIn('ended_at', self.store.asks['%1']['agent_send'])
        # Next tick: agent's reply lands within grace -> ask stays open.
        w.reply['%1'], w.turn_ids['%1'], version['%1'] = 'Checked status.\nNeeds you: no', '%1:agent', 2
        self.clock.now += 1
        obs()
        self.assertEqual(self.store.ask('%1', 't1')['id'], ask['id'])
        self.assertNotIn('agent_send', self.store.asks['%1'])


if __name__ == '__main__':
    unittest.main()


class TetherZoneDayTest(unittest.TestCase):
    """B351: Attention's "today" starts at midnight in the Tether zone, not the host zone."""

    def test_today_starts_at_midnight_in_the_tether_zone(self):
        from zoneinfo import ZoneInfo
        at = datetime(2026, 11, 22, 3, 0, tzinfo=timezone.utc).timestamp()  # New York 21 Nov 22:00, Kolkata 22 Nov 08:30
        cases = {'America/New_York': datetime(2026, 11, 21, 5, 0, tzinfo=timezone.utc),
                 'Asia/Kolkata': datetime(2026, 11, 21, 18, 30, tzinfo=timezone.utc)}
        for name, start in cases.items():
            with self.subTest(zone=name), mock.patch.object(tether_zone, 'zone', return_value=ZoneInfo(name)):
                self.assertEqual(attention._local_midnight(at), start.timestamp())

    def test_automation_log_uses_the_same_zone_for_the_name_and_today(self):
        clock = Clock(datetime(2026, 11, 21, 12, tzinfo=timezone.utc).timestamp())
        audit = FakeLog(clock)
        audit.record('auto.stale_ask', 'Moved an ask to Later')
        clock.now = datetime(2026, 11, 22, 3, tzinfo=timezone.utc).timestamp()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        store = attention.Attention(Path(folder) / 'attention.json', clock, log=audit)
        cases = (
            ('America/New_York', datetime(2026, 11, 21, 5, tzinfo=timezone.utc), 1, 'Asia/Kolkata'),
            ('Asia/Kolkata', datetime(2026, 11, 21, 18, 30, tzinfo=timezone.utc), 0, 'America/New_York'),
        )
        for name, start, count, changed in cases:
            with self.subTest(zone=name), mock.patch.object(tether_zone, 'name', return_value=name) as zone_name:
                # A preference change after the first read must not affect this response.
                zone_name.side_effect = [name, changed, changed]
                log = store.automation_log()
                self.assertEqual(log['zone'], name)
                self.assertEqual(log['today_start'], start.timestamp())
                self.assertEqual(log['handled_today'], count)
                zone_name.assert_called_once_with()


class SandboxAlertInteractionTest(unittest.TestCase):
    """B1523: Needs you replies and approval prompts are not lost under an open sandbox alert."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.clock = Clock()
        self.store = attention.Attention(Path(self.dir.name) / 'attention.json', self.clock, on_urgent=mock.Mock())
        self.world = World(self.store)

    def _agy(self, pane='%1', thread='t1', pid=42002, start='9900'):
        return entry(pane, thread, agent='antigravity', owner_pid=pid, process_start=start)

    def test_needs_you_reply_not_lost_under_open_alert_and_raises_after_handled(self):
        pane = self._agy()
        alert = self.store.raise_alert('%1', 't1', 'Sandbox failed', process_key='42002:9900', urgent=True)
        self.world.turn('%1', 'Next: Pick option A or B.\nNeeds you: yes', 10, turn_id='turn-1')
        self.world.observe(pane)

        # While the alert is active, it stays on top and the turn is NOT consumed in turns history.
        self.assertEqual(self.store.ask('%1', 't1')['kind'], 'alert')
        self.assertNotIn('t1', self.store.turns)
        self.assertFalse(self.store.note_reply('%1', 't1', 'Next: Pick option A or B.\nNeeds you: yes', 'turn-1'))
        self.assertNotIn('t1', self.store.turns)

        # Marking the alert Handled lets the next observe() evaluate and raise the Needs you reply.
        self.assertIsNotNone(self.store.act('%1', 't1', 'handled', ask_id=alert['id']))
        self.assertIsNone(self.store.ask('%1', 't1'))
        self.world.observe(pane)
        raised = self.store.ask('%1', 't1')
        self.assertIsNotNone(raised)
        self.assertEqual(raised['kind'], 'reply')
        self.assertEqual(raised['next'], 'Pick option A or B.')
        self.assertIn('turn-1', self.store.turns['t1']['history'])

    def test_needs_you_reply_without_turn_id_raises_after_alert_handled(self):
        pane = self._agy()
        self.world.turn('%1', 'Earlier turn.\nNeeds you: no', 10, turn_id=None)
        self.world.observe(pane)
        self.assertIsNone(self.store.ask('%1', 't1'))

        alert = self.store.raise_alert('%1', 't1', 'Sandbox failed', process_key='42002:9900', urgent=True)
        self.world.turn('%1', 'Next: Confirm deployment.\nNeeds you: yes', 20, turn_id=None)
        self.world.observe(pane)
        self.assertEqual(self.store.ask('%1', 't1')['kind'], 'alert')

        self.store.act('%1', 't1', 'handled', ask_id=alert['id'])
        self.world.observe(pane)
        raised = self.store.ask('%1', 't1')
        self.assertIsNotNone(raised)
        self.assertEqual(raised['kind'], 'reply')
        self.assertEqual(raised['next'], 'Confirm deployment.')

    def test_approval_prompt_not_lost_under_open_alert_and_raises_after_handled(self):
        pane = self._agy()
        alert = self.store.raise_alert('%1', 't1', 'Sandbox failed', process_key='42002:9900', urgent=True)
        self.world.status['%1'] = APPROVAL
        self.world.observe(pane)
        self.assertEqual(self.store.ask('%1', 't1')['kind'], 'alert')

        self.store.act('%1', 't1', 'handled', ask_id=alert['id'])
        self.world.observe(pane)
        raised = self.store.ask('%1', 't1')
        self.assertIsNotNone(raised)
        self.assertEqual(raised['kind'], 'approval')
        self.assertIn('Run the migration?', raised['next'])

    def test_deferred_alert_allows_live_approval_and_new_reply_asks(self):
        for action in ('later', 'snooze'):
            with self.subTest(action=action, kind='approval'):
                pane = self._agy(pane='%2', thread=f't2-{action}')
                alert = self.store.raise_alert('%2', pane['thread'], 'Sandbox failed',
                                               process_key='42002:9900', urgent=True)
                self.store.act('%2', pane['thread'], action, ask_id=alert['id'])
                self.world.status['%2'] = APPROVAL
                self.world.observe(pane)
                ask = self.store.ask('%2', pane['thread'])
                self.assertEqual(ask['kind'], 'approval')
                self.assertNotIn('process', self.store.asks['%2'])
                self.assertIsNone(ask['snoozed_until'])
                self.assertIsNone(ask['later'])

                # Deferred alert survives a restart while the approval prompt is open.
                reloaded = attention.Attention(self.store.path, self.clock, on_urgent=mock.Mock())
                self.assertEqual(reloaded.deferred_alerts['%2']['id'], alert['id'])

                # Handling the approval restores the deferred alert with its Later/Snooze state intact.
                self.assertIsNotNone(reloaded.act('%2', pane['thread'], 'handled', ask_id=ask['id']))
                reloaded_world = World(reloaded)
                reloaded_world.status['%2'] = {'state': 'Idle'}
                reloaded_world.observe(pane)
                restored = reloaded.ask('%2', pane['thread'])
                self.assertIsNotNone(restored)
                self.assertEqual(restored['kind'], 'alert')
                self.assertEqual(restored['id'], alert['id'])
                if action == 'later':
                    self.assertIsNotNone(restored['later'])
                    self.assertIn(alert['id'], [item['id'] for item in reloaded.later_asks()])
                else:
                    self.assertGreater(restored['snoozed_until'], self.clock.now)
                    self.assertNotIn(alert['id'], [item['id'] for item in reloaded.waiting()])
                    self.clock.now += 25 * 3600
                    reloaded_world.observe(pane)
                    self.assertIn(alert['id'], [item['id'] for item in reloaded.waiting()])
                # Clean up alert from self.store for next subTest.
                self.store.asks.pop('%2', None)
                self.store.deferred_alerts.pop('%2', None)
                self.world.status['%2'] = {'state': 'Idle'}

            with self.subTest(action=action, kind='reply'):
                pane = self._agy(pane='%3', thread=f't3-{action}')
                alert = self.store.raise_alert('%3', pane['thread'], 'Sandbox failed',
                                               process_key='42002:9900', urgent=True)
                self.store.act('%3', pane['thread'], action, ask_id=alert['id'])
                # A "Needs you: no" reply leaves the deferred alert alone.
                self.world.turn('%3', 'Done.\nNeeds you: no', 10, turn_id=f'no-{action}')
                self.world.observe(pane)
                self.assertEqual(self.store.ask('%3', pane['thread'])['kind'], 'alert')
                # A "Needs you: yes" reply raises cleanly while holding the deferred alert.
                self.world.turn('%3', 'Next: Review this.\nNeeds you: yes', 20, turn_id=f'yes-{action}')
                self.world.observe(pane)
                ask = self.store.ask('%3', pane['thread'])
                self.assertEqual(ask['kind'], 'reply')
                self.assertEqual(ask['next'], 'Review this.')
                self.assertNotIn('process', self.store.asks['%3'])
                self.assertIsNone(ask['snoozed_until'])
                self.assertIsNone(ask['later'])

                # Reload from disk to confirm the held alert persists across restarts.
                reloaded = attention.Attention(self.store.path, self.clock, on_urgent=mock.Mock())
                self.assertEqual(reloaded.deferred_alerts['%3']['id'], alert['id'])

                # Handling the reply restores the deferred alert with its Later/Snooze state intact.
                self.assertIsNotNone(reloaded.act('%3', pane['thread'], 'handled', ask_id=ask['id']))
                reloaded_world = World(reloaded)
                reloaded_world.turn('%3', 'Next: Review this.\nNeeds you: yes', 20, turn_id=f'yes-{action}')
                reloaded_world.observe(pane)
                restored = reloaded.ask('%3', pane['thread'])
                self.assertIsNotNone(restored)
                self.assertEqual(restored['kind'], 'alert')
                self.assertEqual(restored['id'], alert['id'])
                if action == 'later':
                    self.assertIsNotNone(restored['later'])
                    self.assertIn(alert['id'], [item['id'] for item in reloaded.later_asks()])
                else:
                    self.assertGreater(restored['snoozed_until'], self.clock.now)
                    self.assertNotIn(alert['id'], [item['id'] for item in reloaded.waiting()])
                    self.clock.now += 25 * 3600
                    reloaded_world.observe(pane)
                    self.assertIn(alert['id'], [item['id'] for item in reloaded.waiting()])
                self.store.asks.pop('%3', None)
                self.store.deferred_alerts.pop('%3', None)

    def test_deferred_alert_survives_one_tick_flicker_and_drops_on_process_change(self):
        orig = self._agy(pane='%4', thread='t4', pid=42002, start='9900')
        flicker = self._agy(pane='%4', thread='t4', pid=43000, start='12000')
        alert = self.store.raise_alert('%4', 't4', 'Sandbox failed', process_key='42002:9900', urgent=True)
        self.store.act('%4', 't4', 'later', ask_id=alert['id'])
        self.world.status['%4'] = APPROVAL
        self.world.observe(orig)
        self.assertEqual(self.store.ask('%4', 't4')['kind'], 'approval')
        self.assertIn('%4', self.store.deferred_alerts)

        # One-tick owner_pid flicker keeps the held alert; returning to orig resets the counter.
        self.world.observe(flicker)
        self.assertIn('%4', self.store.deferred_alerts)
        self.world.observe(orig)
        self.assertIn('%4', self.store.deferred_alerts)

        # Two consecutive ticks with a new process drop the held alert.
        self.world.observe(flicker)
        self.assertIn('%4', self.store.deferred_alerts)
        self.world.observe(flicker)
        self.assertNotIn('%4', self.store.deferred_alerts)

        # Once the prompt ends, no stale alert returns.
        self.world.status['%4'] = {'state': 'Idle'}
        self.world.observe(flicker)
        self.assertIsNone(self.store.ask('%4', 't4'))

    def test_held_snooze_alert_returns_at_snooze_end_over_open_approval(self):
        pane = self._agy(pane='%5', thread='t5')
        alert = self.store.raise_alert('%5', 't5', 'Sandbox failed', process_key='42002:9900', urgent=True)
        self.store.act('%5', 't5', 'snooze', ask_id=alert['id'], seconds=3600)
        self.world.status['%5'] = APPROVAL
        self.world.observe(pane)
        self.assertEqual(self.store.ask('%5', 't5')['kind'], 'approval')
        self.assertIn('%5', self.store.deferred_alerts)

        # Advance past the 1 h snooze while the approval prompt stays on screen: alert returns immediately.
        self.clock.now += 3 * 3600
        self.world.observe(pane)
        waiting = self.store.waiting()
        self.assertEqual([item['id'] for item in waiting], [alert['id']])
        self.assertEqual(self.store.ask('%5', 't5')['kind'], 'alert')
        self.assertNotIn('%5', self.store.deferred_alerts)
        self.assertNotIn('dismissed', self.store.seen.get('%5', {}))

        # After Handled on the alert, the approval prompt still on screen comes back.
        self.assertIsNotNone(self.store.act('%5', 't5', 'handled', ask_id=alert['id']))
        self.world.observe(pane)
        restored_prompt = self.store.ask('%5', 't5')
        self.assertIsNotNone(restored_prompt)
        self.assertEqual(restored_prompt['kind'], 'approval')

    def test_held_snooze_alert_returns_at_snooze_end_and_parks_open_reply(self):
        pane = self._agy(pane='%6', thread='t6')
        alert = self.store.raise_alert('%6', 't6', 'Sandbox failed', process_key='42002:9900', urgent=True)
        self.store.act('%6', 't6', 'snooze', ask_id=alert['id'], seconds=3600)
        self.world.turn('%6', 'Next: Confirm plan.\nNeeds you: yes', 10, turn_id='t6-turn-1')
        self.world.observe(pane)
        reply_ask = self.store.ask('%6', 't6')
        self.assertEqual(reply_ask['kind'], 'reply')
        self.assertIn('%6', self.store.deferred_alerts)

        # Advance past the 1 h snooze while the reply ask is still open: alert returns to waiting(), reply is parked.
        self.clock.now += 3 * 3600
        self.world.observe(pane)
        self.assertEqual([item['id'] for item in self.store.waiting()], [alert['id']])
        self.assertEqual(self.store.ask('%6', 't6')['kind'], 'alert')
        self.assertNotIn('%6', self.store.deferred_alerts)
        self.assertIn('t6', self.store.parked)
        self.assertEqual(self.store.parked['t6']['id'], reply_ask['id'])

        # After Handled on the alert, the parked reply comes back once with the same id.
        self.assertIsNotNone(self.store.act('%6', 't6', 'handled', ask_id=alert['id']))
        self.world.observe(pane)
        restored = self.store.ask('%6', 't6')
        self.assertIsNotNone(restored)
        self.assertEqual(restored['kind'], 'reply')
        self.assertEqual(restored['id'], reply_ask['id'])
        self.assertNotIn('t6', self.store.parked)
        self.assertEqual([item['id'] for item in self.store.waiting()], [reply_ask['id']])

        # A second observe() tick does not duplicate or alter the restored reply.
        self.world.observe(pane)
        self.assertEqual(self.store.ask('%6', 't6')['id'], reply_ask['id'])
        self.assertEqual(len(self.store.waiting()), 1)

    def test_raise_alert_parks_existing_reply_ask_and_restores_after_handled(self):
        pane = self._agy()
        self.world.turn('%1', 'Next: Answer earlier question.\nNeeds you: yes', 10, turn_id='t-prev')
        self.world.observe(pane)
        reply_ask = self.store.ask('%1', 't1')
        self.assertEqual(reply_ask['kind'], 'reply')

        alert = self.store.raise_alert('%1', 't1', 'Sandbox failed', process_key='42002:9900', urgent=True)
        self.assertEqual(self.store.ask('%1', 't1')['kind'], 'alert')

        self.store.act('%1', 't1', 'handled', ask_id=alert['id'])
        self.world.observe(pane)
        restored = self.store.ask('%1', 't1')
        self.assertIsNotNone(restored)
        self.assertEqual(restored['kind'], 'reply')
        self.assertEqual(restored['id'], reply_ask['id'])
        self.assertEqual(restored['next'], 'Answer earlier question.')

    def test_alert_tolerates_one_tick_flicker_then_clears_on_two_mismatched_ticks(self):
        orig = self._agy(pid=42002, start='9900')
        flicker = self._agy(pid=42000, start='9890')
        self.store.raise_alert('%1', 't1', 'Sandbox failed', process_key='42002:9900', urgent=True)

        self.world.observe(flicker)
        self.assertIsNotNone(self.store.ask('%1', 't1'))
        self.assertTrue(self.store.was_alerted('%1', '42002:9900'))

        self.world.observe(orig)
        self.world.observe()  # missing for one tick
        self.assertIsNotNone(self.store.ask('%1', 't1'))
        self.assertTrue(self.store.was_alerted('%1', '42002:9900'))

        self.world.observe(orig)
        self.world.observe(flicker)
        self.world.observe(flicker)
        self.assertIsNone(self.store.ask('%1', 't1'))
        self.assertFalse(self.store.was_alerted('%1', '42002:9900'))
