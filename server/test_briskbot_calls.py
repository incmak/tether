import unittest_isolated  # noqa: F401 (isolate before importing the server)
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

import briskbot_calls as bot
from urgent_call import CallRefused


class BriskBotSetupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / 'config/calls/briskbot.json'
        self.enterContext(mock.patch.object(bot.paths, 'CALLS_CONFIG', self.config, create=True))
        self.enterContext(mock.patch.dict(os.environ, clear=True))

    def env_config(self):
        old_token = self.root / 'old-token'
        old_token.write_text('env-secret\n')
        os.environ.update(BRISKBOT_URL='https://env.example:8443/', BRISKBOT_POST_TOKEN_FILE=str(old_token))

    def test_env_only_and_partial_config(self):
        self.assertEqual(bot.setup_state(), dict(source=None, url='', address='missing', token='missing', env=False))
        for key in ('BRISKBOT_URL', 'BRISKBOT_POST_TOKEN_FILE'):
            with self.subTest(key=key), mock.patch.dict(os.environ, {key: ''}):
                self.assertIs(bot.setup_state()['env'], True)
        self.env_config()
        self.assertEqual(bot._config(), ('https://env.example:8443', 'env-secret'))
        self.assertEqual(bot.setup_state(), dict(source='env', url='https://env.example:8443', address='ok', token='ok', env=True))
        del os.environ['BRISKBOT_URL']
        self.assertEqual(bot.setup_state(), dict(source='env', url='', address='missing', token='ok', env=True))
        self.assertFalse(bot.available())

    def test_file_only_config_is_private_and_does_not_echo_secret(self):
        self.config.parent.parent.mkdir()
        self.config.parent.parent.chmod(0o755)
        with mock.patch.object(bot.os, 'replace', wraps=os.replace) as replace:
            self.assertEqual(bot.connect('https://file.example/', ' file-secret\n'), 'https://file.example')
        replace.assert_called_once_with(mock.ANY, self.config)
        self.assertEqual(replace.call_args.args[0].parent, self.config.parent)
        self.assertEqual(json.loads(self.config.read_text()), {'url': 'https://file.example', 'token': 'file-secret'})
        self.assertEqual(stat.S_IMODE(self.config.parent.parent.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(self.config.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertEqual(list(self.config.parent.iterdir()), [self.config])
        self.config.parent.chmod(0o755)
        bot.connect('https://file.example', '')
        self.assertEqual(stat.S_IMODE(self.config.parent.stat().st_mode), 0o700)
        self.assertEqual(bot._config(), ('https://file.example', 'file-secret'))
        self.assertEqual(bot.setup_state(), dict(source='tether', url='https://file.example', address='ok', token='ok', env=False))

    def test_tether_precedence_and_disconnect_restores_env(self):
        self.env_config()
        bot.connect('https://file.example', 'file-secret')
        self.assertEqual(bot._config(), ('https://file.example', 'file-secret'))
        self.assertIs(bot.setup_state()['env'], True)
        bot.disconnect()
        bot.disconnect()
        self.assertFalse(self.config.exists())
        self.assertEqual(bot._config(), ('https://env.example:8443', 'env-secret'))

    def test_broken_tether_config_never_uses_env(self):
        self.env_config()
        bot.connect('https://file.example', 'file-secret')
        for content in ('!bad json', '{"url":"http://file.example"}', '[]', '{}'):
            with self.subTest(content=content):
                self.config.write_text(content)
                self.assertEqual(bot.setup_state(), dict(source='tether', url='', address='invalid', token='missing', env=True))
                with self.assertRaisesRegex(CallRefused, '^BriskBot calls not configured$'):
                    bot._config()
        self.config.unlink()
        self.config.symlink_to(self.root / 'missing-config')
        self.assertFalse(bot.available())

    def test_tether_token_must_exist_and_be_valid(self):
        self.env_config()
        self.config.parent.mkdir(parents=True)
        self.config.write_text('{"url":"https://file.example"}')
        self.assertEqual(bot.setup_state()['token'], 'missing')
        self.assertFalse(bot.available())
        for token in ('', 'secret with space', 'secret–unicode', 123, None):
            with self.subTest(token=token):
                self.config.write_text(json.dumps({'url': 'https://file.example', 'token': token}))
                self.assertEqual(bot.setup_state()['token'], 'invalid')
                self.assertFalse(bot.available())
                with self.assertRaisesRegex(ValueError, '^Paste the posting token[.]$'):
                    bot.connect('https://new.example', '')

    def test_blank_uses_only_the_saved_tether_token(self):
        self.env_config()
        with self.assertRaisesRegex(ValueError, '^Paste the posting token[.]$'):
            bot.connect('https://file.example', '')
        bot.connect('https://file.example', 'file-secret')
        self.config.write_text(json.dumps({'url': 'invalid', 'token': 'file-secret'}))
        bot.connect('https://new.example', ' \n')
        self.assertEqual(bot._config(), ('https://new.example', 'file-secret'))

    def test_invalid_inputs_leave_settings_intact_and_errors_hide_token(self):
        bot.connect('https://file.example', 'file-secret')
        for url in ('http://new.example', 'https://example/path', 'https://user@host.example', 'https://host/?a=b', 42):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, '^Enter an HTTPS address for BriskBot[.]$'):
                bot.connect(url, 'other-secret')
        for token in ('secret with space', 'secret\tinside', 'secret\x7f', 'secret–unicode', 'x' * 4097):
            with self.subTest(token=token[:25]), self.assertRaisesRegex(ValueError, '^Enter a valid posting token[.]$'):
                bot.connect('https://new.example', token)
        self.assertEqual(bot._config(), ('https://file.example', 'file-secret'))
        bot.connect('https://new.example', 'x' * 4096)
        self.assertEqual(bot._config()[1], 'x' * 4096)

    def test_config_replace_failure_keeps_previous_credentials(self):
        bot.connect('https://file.example', 'file-secret')
        with mock.patch.object(bot.os, 'fsync', wraps=os.fsync) as sync, \
             mock.patch.object(bot.os, 'replace', side_effect=OSError('Cannot write config')) as replace, \
             self.assertRaisesRegex(OSError, '^Cannot write config$'):
            bot.connect('https://new.example', 'new-secret')
        sync.assert_called_once()
        replace.assert_called_once()
        self.assertEqual(bot._config(), ('https://file.example', 'file-secret'))
        self.assertEqual(list(self.config.parent.iterdir()), [self.config])
