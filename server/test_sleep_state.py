"""Shared resume reservations, with mocked tmux and a controlled clock."""
import unittest_isolated  # noqa: F401

import subprocess
import unittest
from unittest.mock import Mock, patch

import pane_transition
import sleep_state


THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'
OTHER = 'c1a121f8-e24d-43a7-a1fc-e0dfa30e21ba'


class ResumeReservationTests(unittest.TestCase):
    def test_restore_claim_survives_an_owner_check_and_pending_launch_timeout(self):
        now = Mock(return_value=0)
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with patch.object(sleep_state, '_resume_reservations', {}), patch.object(sleep_state, 'monotonic', now):
            with sleep_state.reserve_resumes((THREAD,), '%4', run=run) as owned:
                sleep_state.check_thread_owner(THREAD, [], run=run, owned=owned)
                now.return_value = sleep_state.RESUME_RESERVATION_SECONDS * 2
                with self.assertRaisesRegex(pane_transition.Conflict, 'already resuming this chat in tab %4'):
                    sleep_state.check_thread_owner(THREAD.upper(), [], run=run)
                with sleep_state.reserve_resumes((OTHER,), '%4', run=run) as other:
                    sleep_state.check_thread_owner(OTHER, [], run=run, owned=other)
                    with self.assertRaisesRegex(pane_transition.Conflict, 'already resuming this chat in tab %4'):
                        sleep_state.check_thread_owner(THREAD, [], run=run, owned=other)
            sleep_state.check_thread_owner(THREAD, [], run=run)
