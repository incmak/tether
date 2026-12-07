"""Planner settings merge and validate private state."""
import unittest_isolated  # noqa: F401
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

import call_settings
import paths
from urgent_call import DEFAULT_SETTINGS


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.file = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'settings.json'
        self.enterContext(mock.patch.object(paths, 'URGENT_CALL_SETTINGS', self.file))

    def test_defaults_are_fresh_and_bad_files_are_ignored(self):
        for raw in (None, '{', '[]', '{"mode": null}', '{"day_start": "23:00", "day_end": "01:00"}'):
            if raw:
                self.file.write_text(raw)
            actual = call_settings.load()
            self.assertEqual(actual, DEFAULT_SETTINGS)
            self.assertIsNot(actual, DEFAULT_SETTINGS)

    def test_load_keeps_valid_saved_values(self):
        self.file.write_text(json.dumps(dict(mode='daytime', day_start='09:15', day_end='invalid', extra=1)))
        self.assertEqual(call_settings.load(), dict(mode='daytime', day_start='09:15', day_end='22:00'))

    def test_save_is_private_and_keeps_other_settings(self):
        self.assertEqual(call_settings.save(dict(mode='daytime', day_start='07:00', day_end='21:05')),
                         dict(mode='daytime', day_start='07:00', day_end='21:05'))
        call_settings.save(dict(mode='off'))
        self.assertEqual(call_settings.load(), dict(mode='off', day_start='07:00', day_end='21:05'))
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)

    def test_invalid_save_does_not_replace_settings(self):
        original = call_settings.save(dict(mode='daytime'))
        for invalid in ([], dict(unknown=True), dict(mode='enable'), dict(day_start='8:30'), dict(day_start='08:60'),
                        dict(day_start='22:00'), dict(day_end='06:00'), dict(day_end='24:00'), dict(day_end='１２:００')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                call_settings.save(invalid)
            self.assertEqual(call_settings.load(), original)

    def test_failed_replace_preserves_old_data_and_removes_temp_file(self):
        original = call_settings.save(dict(mode='off'))
        with mock.patch('call_settings.os.replace', side_effect=OSError):
            with self.assertRaises(OSError):
                call_settings.save(dict(mode='on'))
        self.assertEqual(call_settings.load(), original)
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
