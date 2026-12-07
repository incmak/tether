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
        self.config = self.root / 'config/briskbot-calls.json'
        self.token = self.config.with_name('briskbot-call-token')
        self.enterContext(mock.patch.multiple(bot, CONFIG_FILE=self.config, TOKEN_FILE=self.token))
        self.enterContext(mock.patch.dict(os.environ, clear=True))

    def env_config(self):
        old_token = self.root / 'old-token'
        old_token.write_text('env-secret\n')
        os.environ.update(BRISKBOT_URL='https://env.example:8443/', BRISKBOT_POST_TOKEN_FILE=str(old_token))

    def test_env_only_and_partial_config(self):
        self.assertEqual(bot.setup_state(), dict(source=None, url='', address='missing', token='missing'))
        self.env_config()
        self.assertEqual(bot._config(), ('https://env.example:8443', 'env-secret'))
        self.assertEqual(bot.setup_state(), dict(source='env', url='https://env.example:8443', address='ok', token='ok'))
        del os.environ['BRISKBOT_URL']
        self.assertEqual(bot.setup_state(), dict(source='env', url='', address='missing', token='ok'))
        self.assertFalse(bot.available())

    def test_file_only_config_is_private_and_does_not_echo_secret(self):
        # Tether's config folder already exists with its own mode; connect() leaves it as it is.
        self.config.parent.mkdir(mode=0o755)
        with mock.patch.object(bot.os, 'replace', wraps=os.replace) as replace:
            self.assertEqual(bot.connect('https://file.example/', ' file-secret\n'), 'https://file.example')
        self.assertEqual([args[1] for args, _ in replace.call_args_list], [self.token, self.config])
        self.assertEqual(json.loads(self.config.read_text()), {'url': 'https://file.example'})
        self.assertEqual(stat.S_IMODE(self.config.parent.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(self.token.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertEqual(bot._config(), ('https://file.example', 'file-secret'))
        self.assertEqual(bot.setup_state(), dict(source='tether', url='https://file.example', address='ok', token='ok'))

    def test_tether_precedence_and_disconnect_restores_env(self):
        self.env_config()
        bot.connect('https://file.example', 'file-secret')
        self.assertEqual(bot._config(), ('https://file.example', 'file-secret'))
        bot.disconnect()
        bot.disconnect()
        self.assertFalse(self.config.exists())
        self.assertFalse(self.token.exists())
        self.assertEqual(bot._config(), ('https://env.example:8443', 'env-secret'))

    def test_broken_tether_config_never_uses_env(self):
        self.env_config()
        bot.connect('https://file.example', 'file-secret')
        for content in ('!bad json', '{"url":"http://file.example"}', '[]', '{}'):
            with self.subTest(content=content):
                self.config.write_text(content)
                self.assertEqual(bot.setup_state(), dict(source='tether', url='', address='invalid', token='ok'))
                with self.assertRaisesRegex(CallRefused, '^BriskBot calls not configured$'):
                    bot._config()
        self.config.unlink()
        self.config.symlink_to(self.root / 'missing-config')
        self.assertFalse(bot.available())

    def test_tether_token_must_exist_and_be_valid(self):
        self.env_config()
        bot.connect('https://file.example', 'file-secret')
        self.token.unlink()
        self.assertEqual(bot.setup_state()['token'], 'missing')
        self.assertFalse(bot.available())
        for token in (b'', b'secret with space', b'\xff'):
            with self.subTest(token=token):
                self.token.write_bytes(token)
                self.assertEqual(bot.setup_state()['token'], 'invalid')
                self.assertFalse(bot.available())

    def test_blank_uses_only_the_saved_tether_token(self):
        self.env_config()
        with self.assertRaisesRegex(ValueError, '^Paste the posting token[.]$'):
            bot.connect('https://file.example', '')
        bot.connect('https://file.example', 'file-secret')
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
        self.assertEqual(self.token.stat().st_size, 4096)

    def test_config_replace_failure_keeps_previous_credentials(self):
        bot.connect('https://file.example', 'file-secret')
        original_replace = os.replace

        def replace(src, dst):
            if dst == self.config:
                raise OSError('Cannot write config')
            original_replace(src, dst)

        with mock.patch.object(bot.os, 'replace', side_effect=replace), self.assertRaises(OSError):
            bot.connect('https://new.example', 'new-secret')
        self.assertEqual(bot._config(), ('https://file.example', 'file-secret'))
        self.assertCountEqual(self.config.parent.iterdir(), [self.config, self.token])
