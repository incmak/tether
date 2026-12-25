import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import errno
import http.client
import json
import os
import re
import subprocess
import threading
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

import auth
import procinfo
import server


class LoginContrastTests(unittest.TestCase):
    def test_login_text_contrast(self):
        def colors(css):
            rules = {}
            for selector, declarations in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
                rule = rules.setdefault(selector.strip(), {})
                for name, value in re.findall(r'(?:^|;)\s*(color|background(?:-color)?)\s*:\s*([^;]+)', declarations):
                    rule[name.removesuffix('-color')] = value.strip()
            return rules

        def luminance(color):
            self.assertRegex(color, r'(?i)\A#(?:[0-9a-f]{3}|[0-9a-f]{6})\Z')
            hex_digits = color[1:]
            if len(hex_digits) == 3:
                hex_digits = ''.join(digit * 2 for digit in hex_digits)
            channels = [int(hex_digits[i:i + 2], 16) / 255 for i in (0, 2, 4)]
            linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
            return sum(weight * channel for weight, channel in zip((0.2126, 0.7152, 0.0722), linear))

        css = auth.LOGIN_PAGE.split('<style>', 1)[1].split('</style>', 1)[0]
        default_css, light_css = re.split(r'@media\s*\(\s*prefers-color-scheme\s*:\s*light\s*\)\s*\{', css, maxsplit=1)
        defaults = colors(default_css)
        for theme, overrides in [('dark', {}), ('light', colors(light_css))]:
            button = defaults['button'] | overrides.get('button', {})
            body = defaults['body'] | overrides.get('body', {})
            error = defaults['p'] | overrides.get('p', {})
            for text, foreground, background in [('Sign in', button['color'], button['background']),
                                                 ('error', error['color'], body['background'])]:
                with self.subTest(theme=theme, text=text):
                    low, high = sorted((luminance(foreground), luminance(background)))
                    ratio = (high + 0.05) / (low + 0.05)
                    self.assertGreaterEqual(ratio, 4.5, f'{foreground} on {background} is {ratio:.2f}:1')


class TokenFileTests(unittest.TestCase):
    """B1025: only a missing token file gets a new token; a new token signs out every device."""

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / 'token'
        self.enterContext(mock.patch.object(auth, 'TOKEN_FILE', self.path))
        self.enterContext(mock.patch.object(auth, '_token', [None, '']))

    def assert_refused_and_kept(self, content):
        with self.assertRaises(auth.TokenFileError) as error:
            auth.token()
        self.assertIn(str(self.path), str(error.exception))
        self.assertEqual(self.path.read_bytes(), content)

    def test_an_unusable_file_is_refused_and_kept(self):
        for content in (b'', b' \n', b'\xff\xfe'):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                self.assert_refused_and_kept(content)

    def test_a_read_or_stat_error_keeps_the_token(self):
        for method, code in (('read_text', errno.EIO), ('read_text', errno.EMFILE), ('stat', errno.EACCES)):
            with self.subTest(method=method, code=code):
                self.path.write_text('kept\n')
                auth._token[:] = [None, '']
                real = getattr(Path, method)

                def fail(path, *args, **kwargs):
                    if path == self.path:
                        raise OSError(code, os.strerror(code))
                    return real(path, *args, **kwargs)

                with mock.patch.object(Path, method, fail), self.assertRaises(auth.TokenFileError):
                    auth.token()
                self.assertEqual(auth.token(), 'kept')

    def test_a_changed_file_is_read_again_when_its_time_is_the_same(self):
        self.path.write_text('old-token\n')
        self.assertEqual(auth.token(), 'old-token')
        stamp = self.path.stat().st_mtime_ns
        self.path.write_text('')
        os.utime(self.path, ns=(stamp, stamp))
        self.assert_refused_and_kept(b'')
        self.assertEqual(auth._token, [None, ''])
        self.path.write_text('old-token\n')
        os.utime(self.path, ns=(stamp, stamp))
        self.assertEqual(auth.token(), 'old-token')
        other = self.folder / 'other'
        other.write_text('new-token\n')  # the same size and time: only the inode differs
        os.utime(other, ns=(stamp, stamp))
        os.replace(other, self.path)
        self.assertEqual(auth.token(), 'new-token')

    def test_a_link_without_a_target_is_refused_and_kept(self):
        self.path.symlink_to(self.folder / 'away' / 'token')
        for code in (None, errno.EPERM):
            with self.subTest(code=code), \
                    mock.patch.object(auth.os, 'link', side_effect=OSError(code, 'no links') if code else os.link), \
                    self.assertRaises(auth.TokenFileError):
                auth.token()
            self.assertTrue(self.path.is_symlink())

    def test_first_calls_at_the_same_time_get_one_token(self):
        for name, fcntl, link in (('lock file', auth.file_lock.fcntl, os.link),
                                  ('no fcntl, no links', None, OSError(errno.EPERM, 'no links'))):
            with self.subTest(name), mock.patch.object(auth.file_lock, 'fcntl', fcntl), \
                    mock.patch.object(auth.os, 'link', side_effect=link), \
                    mock.patch.object(auth, '_create_token', wraps=auth._create_token) as create:
                self.path.unlink(missing_ok=True)
                start, values = threading.Barrier(8), []

                def read():
                    start.wait()
                    values.append(auth.token())

                threads = [threading.Thread(target=read) for _ in range(8)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(10)
                self.assertEqual(values, [self.path.read_text().strip()] * 8)
                create.assert_called_once()
                self.assertEqual(list(self.folder.glob('.token.*')), [])

    def test_a_token_another_process_publishes_first_wins(self):
        def lose(source, target):
            self.path.write_text('winner\n')
            raise FileExistsError(errno.EEXIST, 'exists')

        with mock.patch.object(auth.os, 'link', lose):
            self.assertEqual(auth.token(), 'winner')
        self.assertEqual(self.path.read_text(), 'winner\n')

    def test_a_file_system_without_hard_links_still_gets_an_owner_only_token(self):
        with mock.patch.object(auth.os, 'link', side_effect=OSError(errno.EPERM, 'no links')) as link:
            value = auth.token()
        link.assert_called_once()
        self.assertEqual(self.path.read_text(), value + '\n')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_a_failed_write_leaves_no_file(self):
        with mock.patch.object(auth.os, 'fsync', side_effect=OSError(errno.ENOSPC, 'full')), \
                self.assertRaises(OSError):
            auth.token()
        self.assertEqual([path.name for path in self.folder.iterdir()], ['token.lock'])


class AuthTests(unittest.TestCase):
    tailscale_header = {'Tailscale-User-Login': 'owner@example.com', 'X-Forwarded-For': '100.64.0.9',
                       'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'phone.test'}
    own_ipv4 = '100.64.0.10'
    own_ipv6 = 'fd7a:115c:a1e0::10'

    def status_response(self, *addresses):
        return SimpleNamespace(stdout=json.dumps({'Self': {'UserID': 1, 'TailscaleIPs': addresses},
                                                  'User': {'1': {'LoginName': 'owner@example.com'}}}))

    def setUp(self):
        self.folder = TemporaryDirectory()
        self.tailscale_status = mock.Mock(return_value=self.status_response(self.own_ipv4, self.own_ipv6))
        self.patches = [mock.patch.object(auth, 'MODE', 'token'), mock.patch.object(auth, 'TOKEN_FILE', Path(self.folder.name) / 'token'),
                        mock.patch.dict(auth._failures, clear=True), mock.patch.object(auth, 'TAILSCALE', True),
                        mock.patch.object(auth, 'TAILSCALE_USERS_FILE', Path(self.folder.name) / 'tailscale-users'),
                        mock.patch.object(auth, '_tailscale_status_cache', None),
                        mock.patch.object(auth, 'subprocess', SimpleNamespace(run=self.tailscale_status,
                                                                            SubprocessError=subprocess.SubprocessError)),
                        mock.patch.dict(os.environ, {'MOBILE_TMUX_TAILSCALE_UIDS': ''})]
        for patch in self.patches:
            patch.start()
        self.http = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=self.http.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        self.port = self.http.server_address[1]

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        for patch in self.patches:
            patch.stop()
        self.folder.cleanup()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port)
        connection.request(method, path, body=body, headers=dict({'Host': 'phone.test'}, **(headers or {})))
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def sign_in(self, token):
        return self.request('POST', '/mobile/login', urlencode({'token': token}),
                            {'Origin': 'http://phone.test', 'Content-Type': 'application/x-www-form-urlencoded'})

    def test_token_file_is_created_private_and_stable(self):
        first = auth.token()
        self.assertEqual(first, auth.token())
        self.assertEqual(auth.TOKEN_FILE.stat().st_mode & 0o777, 0o600)

    def test_pages_and_api_need_sign_in(self):
        page, _ = self.request('GET', '/mobile/chat/')
        self.assertEqual((page.status, page.getheader('Location')), (302, '/mobile/login'))
        for path in ('/', '/mobile/', '/chat'):  # the tmux-chat UI is the default page
            page, _ = self.request('GET', path)
            self.assertEqual((page.status, page.getheader('Location')), (301, '/chat/'), path)
        for path in ('/mobile/api/sessions', '/mobile/api/chat?session=%251', '/mobile/api/stream', '/mobile/app.js'):
            self.assertIn(self.request('GET', path)[0].status, (302, 401), path)
        post, _ = self.request('POST', '/mobile/api/message', json.dumps({'message': 'x'}),
                               {'Origin': 'http://phone.test', 'X-Codex-Mobile': '1', 'Content-Length': '15'})
        self.assertEqual(post.status, 401)
        self.assertEqual(self.request('DELETE', '/mobile/api/session', '{}', {'Origin': 'http://phone.test', 'X-Codex-Mobile': '1'})[0].status, 401)

    def test_old_v2_addresses_open_the_chat_page(self):
        for path, target in (('/chat/v2', '/chat/'), ('/chat/v2/?session=%25308', '/chat/?session=%25308'),
                             ('/chat/v2/assets/x.js', '/chat/'), ('/mobile/ui', '/chat/')):
            page, _ = self.request('GET', path)
            self.assertEqual((page.status, page.getheader('Location')), (302, target), path)
        switch, _ = self.request('POST', '/mobile/ui', 'ui=v2', {'Origin': 'http://phone.test'})
        self.assertEqual((switch.status, switch.getheader('Location')), (303, '/chat/'))
        # An open v2 page asks this when its stream ends. Another shape makes it offer Reload.
        self.assertEqual(self.request('GET', '/mobile/api/v2/health')[0].status, 401)
        health, data = self.request('GET', '/mobile/api/v2/health', headers=self.tailscale_header)
        self.assertEqual((health.status, json.loads(data)['value']['shape']), (200, 'closed'))

    def test_your_tailscale_login_signs_in_without_the_token(self):
        for address in ('100.64.0.9', 'fd7a:115c:a1e0::9 '):
            with self.subTest(address=address):
                headers = {**self.tailscale_header, 'Tailscale-User-Login': 'Owner@example.com', 'X-Forwarded-For': address}
                page, _ = self.request('GET', '/mobile/chat/', headers=headers)
                self.assertEqual(page.status, 200)
                login, _ = self.request('GET', '/mobile/login', headers=headers)
                self.assertEqual((login.status, login.getheader('Location')), (302, '/chat/'))
        self.tailscale_status.assert_called_once_with(['tailscale', 'status', '--json'], capture_output=True,
                                                      text=True, timeout=5, check=True)

    def test_tailscale_needs_token_for_local_or_invalid_forwarded_ip(self):
        with mock.patch.object(procinfo, 'tcp_peer_uid', return_value=0):
            for address in (self.own_ipv4, self.own_ipv6, self.own_ipv6 + '%eth0', '::ffff:' + self.own_ipv4,
                            None, '', '100.64.0.9, 100.64.0.8', 'garbage', '127.0.0.2', '::1', '::ffff:127.0.0.1'):
                with self.subTest(address=address):
                    headers = dict(self.tailscale_header)
                    if address is None:
                        del headers['X-Forwarded-For']
                    else:
                        headers['X-Forwarded-For'] = address
                    page, _ = self.request('GET', '/mobile/chat/', headers=headers)
                    self.assertEqual((page.status, page.getheader('Location')), (302, '/mobile/login'))
                    login, body = self.request('GET', '/mobile/login', headers=headers)
                    self.assertEqual(login.status, 200)
                    self.assertIn(b'Access token', body)
            headers = {**self.tailscale_header, 'x-forwarded-for': self.own_ipv4}
            page, _ = self.request('GET', '/mobile/chat/', headers=headers)
            self.assertEqual((page.status, page.getheader('Location')), (302, '/mobile/login'))

    def test_tailscale_retries_own_ip_lookup_with_a_users_file(self):
        auth.TAILSCALE_USERS_FILE.write_text('friend@example.com\n')
        headers = {**self.tailscale_header, 'Tailscale-User-Login': 'friend@example.com'}
        self.tailscale_status.side_effect = [FileNotFoundError(), self.status_response(),
                                            self.status_response(self.own_ipv4, self.own_ipv6)]
        with mock.patch.object(procinfo, 'tcp_peer_uid', return_value=0):
            for calls in (1, 2):
                page, _ = self.request('GET', '/mobile/chat/', headers=headers)
                self.assertEqual((page.status, page.getheader('Location')), (302, '/mobile/login'))
                self.assertEqual(self.tailscale_status.call_count, calls)
            self.assertEqual(self.request('GET', '/mobile/chat/', headers=headers)[0].status, 200)
            self.assertEqual(self.tailscale_status.call_count, 3)

    def test_tailscale_expires_own_ips_after_300_seconds(self):
        self.tailscale_status.side_effect = [self.status_response(self.own_ipv4), self.status_response('100.64.0.9')]
        with mock.patch.object(procinfo, 'tcp_peer_uid', return_value=0), \
                mock.patch.object(auth.time, 'monotonic', return_value=1000) as clock:
            self.assertEqual(self.request('GET', '/mobile/chat/', headers=self.tailscale_header)[0].status, 200)
            clock.return_value = 1299.999
            self.assertEqual(self.request('GET', '/mobile/chat/', headers=self.tailscale_header)[0].status, 200)
            self.assertEqual(self.tailscale_status.call_count, 1)
            clock.return_value = 1300
            page, _ = self.request('GET', '/mobile/chat/', headers=self.tailscale_header)
            self.assertEqual((page.status, page.getheader('Location')), (302, '/mobile/login'))
            self.assertEqual(self.tailscale_status.call_count, 2)

    def test_other_tailscale_logins_and_the_off_switch_still_need_the_token(self):
        headers = {**self.tailscale_header, 'Tailscale-User-Login': 'friend@example.com'}
        page, _ = self.request('GET', '/mobile/chat/', headers=headers)
        self.assertEqual((page.status, page.getheader('Location')), (302, '/mobile/login'))
        self.assertEqual(self.request('GET', '/mobile/login', headers=headers)[0].status, 200)
        with mock.patch.object(auth, 'TAILSCALE', False):
            page, _ = self.request('GET', '/mobile/chat/', headers=self.tailscale_header)
            self.assertEqual(page.getheader('Location'), '/mobile/login')
        handler = SimpleNamespace(headers=self.tailscale_header, client_address=('100.64.0.5', 12345),
                                  connection=mock.Mock())
        with mock.patch.object(procinfo, 'tcp_peer_uid', return_value=0) as lookup:
            self.assertFalse(auth.tailscale_signed_in(handler))
            lookup.assert_not_called()

    def test_tailscale_needs_the_token_when_socket_owner_is_untrusted_or_unknown(self):
        for uid in (os.getuid() + 1, None):
            with self.subTest(uid=uid), mock.patch.object(procinfo, 'tcp_peer_uid', return_value=uid):
                page, _ = self.request('GET', '/mobile/chat/', headers=self.tailscale_header)
                self.assertEqual((page.status, page.getheader('Location')), (302, '/mobile/login'))
                login, body = self.request('GET', '/mobile/login', headers=self.tailscale_header)
                self.assertEqual(login.status, 200)
                self.assertIn(b'Access token', body)

    def test_tailscale_accepts_an_explicitly_configured_uid(self):
        uid = os.getuid() + 1
        with mock.patch.dict(os.environ, MOBILE_TMUX_TAILSCALE_UIDS=f'{uid}, {uid + 1}'), \
                mock.patch.object(procinfo, 'tcp_peer_uid', return_value=uid):
            auth.check_startup('127.0.0.1')
            page, _ = self.request('GET', '/mobile/chat/', headers=self.tailscale_header)
            self.assertEqual(page.status, 200)

    def test_startup_rejects_invalid_tailscale_uid_lists(self):
        for value in ('-1', 'root', '1001,', '1_001'):
            with self.subTest(value=value), mock.patch.dict(os.environ, MOBILE_TMUX_TAILSCALE_UIDS=value):
                with self.assertRaisesRegex(SystemExit, 'MOBILE_TMUX_TAILSCALE_UIDS.*non-negative integers'):
                    auth.check_startup('127.0.0.1')

    def test_tailscale_caches_uid_but_rechecks_login_and_trusted_uids_on_keep_alive(self):
        uid = os.getuid() + 1
        with mock.patch.object(server.Handler, 'protocol_version', 'HTTP/1.1'), \
                mock.patch.object(procinfo, 'tcp_peer_uid', return_value=uid) as lookup, \
                mock.patch.object(auth, 'tailscale_users', return_value={'owner@example.com'}) as users, \
                closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)) as connection:
            def request():
                connection.request('GET', '/mobile/login', headers=self.tailscale_header)
                response = connection.getresponse()
                response.read()
                return response.status

            with mock.patch.dict(os.environ, MOBILE_TMUX_TAILSCALE_UIDS=str(uid)):
                self.assertEqual(request(), 302)
                users.return_value = set()
                self.assertEqual(request(), 200)
                users.return_value = {'owner@example.com'}
            self.assertEqual(request(), 200)
            lookup.assert_called_once()
            self.assertEqual(users.call_count, 3)

    def test_tailscale_caches_failed_lookups_on_keep_alive(self):
        with mock.patch.object(server.Handler, 'protocol_version', 'HTTP/1.1'), \
                mock.patch.object(procinfo, 'tcp_peer_uid', side_effect=OSError('lookup failed')) as lookup, \
                closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)) as connection:
            for _ in range(2):
                connection.request('GET', '/mobile/login', headers=self.tailscale_header)
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(b'Access token', response.read())
            lookup.assert_called_once()

    def test_request_without_tailscale_header_does_no_lookup(self):
        with mock.patch.object(procinfo, 'tcp_peer_uid') as lookup:
            page, _ = self.request('GET', '/mobile/chat/')
            self.assertEqual((page.status, page.getheader('Location')), (302, '/mobile/login'))
            lookup.assert_not_called()
            self.tailscale_status.assert_not_called()

    def test_login_page_and_icons_are_public(self):
        response, page = self.request('GET', '/mobile/login')
        self.assertEqual(response.status, 200)
        self.assertIn(b'<title>Tether</title>', page)
        self.assertIn(b'<label for="access-token">Access token', page)
        self.assertIn(b'id="access-token" name="token" type="password"', page)
        self.assertEqual(self.request('GET', '/mobile/icon-192.png')[0].status, 200)

    def test_right_token_sets_a_session_cookie(self):
        response, _ = self.sign_in(auth.token())
        cookie = response.getheader('Set-Cookie')
        self.assertEqual((response.status, response.getheader('Location')), (303, '/chat/'))
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Strict', cookie)
        self.assertNotIn(auth.token(), cookie)
        page, _ = self.request('GET', '/mobile/chat/', headers={'Cookie': cookie.split(';')[0]})
        self.assertEqual(page.status, 200)

    def test_outbox_discard_requires_cookie_origin_and_write_header(self):
        response, _ = self.sign_in(auth.token())
        headers = {'Cookie': response.getheader('Set-Cookie').split(';')[0],
                   'Origin': 'http://phone.test', 'X-Codex-Mobile': '1'}
        path = '/mobile/api/outbox/discard'
        for missing, status in (('Cookie', 401), ('Origin', 403), ('X-Codex-Mobile', 403)):
            with self.subTest(missing=missing):
                response, _ = self.request('POST', path, '{}', {k: v for k, v in headers.items() if k != missing})
                self.assertEqual(response.status, status)
        response, _ = self.request('POST', path, '{}', {**headers, 'Origin': 'https://evil.test'})
        self.assertEqual(response.status, 403)
        # The browser through Tailscale Serve: a socket of another user, in no tmux pane (B1379).
        with mock.patch.object(server.caller_pane, 'locate', return_value=None):
            response, _ = self.request('POST', path, '{}', headers)
        self.assertEqual(response.status, 400)  # the authenticated request reaches the discard validator

    def test_terminal_ime_script_requires_sign_in(self):
        path = '/mobile/terminal-ime.js'
        response, _ = self.request('GET', path)
        self.assertIn(response.status, (302, 401))
        login, _ = self.sign_in(auth.token())
        cookie = login.getheader('Set-Cookie').split(';')[0]
        response, body = self.request('GET', path, headers={'Cookie': cookie})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get_content_type(), 'text/javascript')
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        self.assertIn(b'TetherTerminalIme', body)

    def test_wrong_token_and_forged_cookie_are_refused(self):
        response, page = self.sign_in('nope')
        self.assertEqual(response.status, 401)
        self.assertIn(b'aria-describedby="login-error"', page)
        self.assertIn(b'<p id="login-error">', page)
        self.assertEqual(self.request('GET', '/mobile/api/sessions', headers={'Cookie': auth.COOKIE + '=forged'})[0].status, 401)

    def test_client_id_uses_the_proxy_address_only_when_trusted_and_local(self):
        with mock.patch.object(auth, 'TRUST_FORWARDED', False):
            self.assertEqual(auth.client_id('127.0.0.1', '9.9.9.9'), '127.0.0.1')  # off by default
        with mock.patch.object(auth, 'TRUST_FORWARDED', True):
            self.assertEqual(auth.client_id('127.0.0.1', '1.1.1.1, 9.9.9.9'), '9.9.9.9')  # the proxy's own entry, not the client's
            self.assertEqual(auth.client_id('127.0.0.1', None), '127.0.0.1')
            self.assertEqual(auth.client_id('203.0.113.5', '9.9.9.9'), '203.0.113.5')  # a direct caller cannot pick its own identity

    def test_repeated_failures_are_blocked_even_for_the_right_token(self):
        for _ in range(auth.LIMIT):
            self.sign_in('nope')
        response, data = self.sign_in(auth.token())
        self.assertEqual(response.status, 401)
        self.assertIn(b'Too many', data)

    def test_login_from_another_site_is_refused(self):
        response, _ = self.request('POST', '/mobile/login', urlencode({'token': auth.token()}), {'Origin': 'https://evil.test'})
        self.assertEqual(response.status, 403)

    def test_origin_must_match_host_but_either_scheme_works(self):
        self.assertTrue(auth.same_origin('http://a:1', 'a:1'))
        self.assertTrue(auth.same_origin('https://a', 'a'))
        self.assertFalse(auth.same_origin('https://b', 'a'))
        self.assertFalse(auth.same_origin('', 'a'))
        self.assertFalse(auth.same_origin('null', 'a'))

    def test_proxy_mode_trusts_the_proxy_only_on_loopback(self):
        with mock.patch.object(auth, 'MODE', 'proxy'):
            self.assertTrue(auth.signed_in(None))
            auth.check_startup('127.0.0.1')
            with self.assertRaises(SystemExit):
                auth.check_startup('0.0.0.0')

    def test_non_ascii_cookie_and_token_are_refused_without_crashing(self):
        self.assertFalse(auth.signed_in(auth.COOKIE + '=caf\u00e9'))
        self.assertEqual(auth.attempt('client', 'caf\u00e9'), 'wrong')
        self.assertEqual(len(auth._failures['client']), 1)  # and it counts as a failed attempt
        page, _ = self.request('GET', '/mobile/chat/', headers={'Cookie': (auth.COOKIE + '=caf\u00e9').encode('latin-1')})
        self.assertEqual(page.status, 302)

    def test_login_with_a_non_numeric_content_length_is_a_bad_request(self):
        response, _ = self.request('POST', '/mobile/login', None, {'Origin': 'http://phone.test', 'Content-Length': 'abc'})
        self.assertEqual(response.status, 400)

    def test_live_terminal_is_proxied_only_after_sign_in(self):
        import socket
        upstream = socket.socket()
        upstream.bind(('127.0.0.1', 0))
        upstream.listen(1)
        seen = []

        def serve():
            connection, _ = upstream.accept()
            seen.append(connection.recv(4096).decode())
            connection.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi')
            connection.close()
        threading.Thread(target=serve, daemon=True).start()
        # The test runner may sit in a tmux pane; the browser here comes through a proxy of another user (B1379).
        with mock.patch.object(server, 'TTYD_PORT', upstream.getsockname()[1]), \
                mock.patch.object(server.answer_gate.caller_pane, 'locate', return_value=None):
            self.assertEqual(self.request('GET', '/terminal/live/')[0].status, 302)
            self.assertEqual(seen, [])
            cookie = self.sign_in(auth.token())[0].getheader('Set-Cookie').split(';')[0]
            response, body = self.request('GET', '/terminal/live/?arg=%241', headers={'Cookie': cookie})
        upstream.close()
        self.assertEqual((response.status, body), (200, b'hi'))
        self.assertIn('GET /terminal/live/?arg=%241 HTTP/1.1', seen[0])
        self.assertNotIn(auth.COOKIE, seen[0])   # the sign-in cookie is not handed on to ttyd

    def live_listener(self):
        import browser
        from functools import partial
        http = ThreadingHTTPServer(('127.0.0.1', 0),
                                   partial(server.BrowserLiveOriginHandler, panel_browser=browser.BROWSER))
        threading.Thread(target=http.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        return http.server_address[1]

    def live_request(self, port, method, path, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', port)
        connection.request(method, path, headers=dict({'Host': 'phone.test:7698'}, **(headers or {})))
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def fake_container(self, answers):
        """A Unix socket that stands in for the container: it records each request and sends the next answer."""
        import socket
        import tempfile
        from types import SimpleNamespace
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = folder.name + '/web.sock'
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.bind(path)
        upstream.listen(4)
        stopping = threading.Event()
        seen = []

        def serve():
            for answer in answers:
                connection, _ = upstream.accept()
                if stopping.is_set():
                    connection.close()
                    return
                seen.append(connection.recv(4096).decode())
                connection.sendall(answer)
                if b'101 Switching' in answer:
                    seen.append(connection.recv(4096))
                    connection.sendall(b'\x81\x02hi')
                connection.close()
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()

        def stop():
            stopping.set()
            if thread.is_alive():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake:
                    wake.connect(path)
                thread.join(timeout=2)
            upstream.close()

        self.addCleanup(stop)
        return SimpleNamespace(web_auth=lambda: 'Basic c2VjcmV0', web_sock=path), seen

    def test_main_origin_never_serves_the_live_view(self):
        import browser
        container, seen = self.fake_container([b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok'])
        cookie = self.sign_in(auth.token())[0].getheader('Set-Cookie').split(';')[0]
        with mock.patch.object(browser.BROWSER, 'container', container):
            response, body = self.request('GET', '/browser/live/index.html', headers={'Cookie': cookie})
        self.assertNotEqual((response.status, body), (200, b'ok'))
        self.assertEqual(seen, [])

    def test_live_listeners_bound_to_separate_sockets(self):
        from types import SimpleNamespace
        cookie = self.sign_in(auth.token())[0].getheader('Set-Cookie').split(';')[0]
        headers = {'Cookie': cookie, 'Connection': 'Upgrade', 'Upgrade': 'websocket'}
        listeners, requests = [], []
        for label in ('test', 'signed'):
            container, seen = self.fake_container([
                b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s' % (len(label), label.encode())])
            container.live_port = 0
            container.web_auth = lambda label=label: 'Basic ' + label
            listener = server.start_browser_live_origin('127.0.0.1', SimpleNamespace(container=container))
            self.addCleanup(listener.server_close)
            self.addCleanup(listener.shutdown)
            listeners.append(listener.server_address[1])
            requests.append(seen)

        for port, other in (listeners, listeners[::-1]):
            refused, _ = self.live_request(port, 'GET', '/browser/live/api/websockets', dict(
                headers, Host=f'phone.test:{port}', Origin=f'http://phone.test:{other}'))
            self.assertEqual(refused.status, 403)
        self.assertEqual(requests, [[], []])

        for port, other, label in zip(listeners, listeners[::-1], ('test', 'signed')):
            # Even a forged Host and a query asking for the other browser cannot change the bound container.
            reply, body = self.live_request(port, 'GET', '/browser/live/?browser=' + ('signed' if label == 'test' else 'test'),
                                            dict(headers, Host=f'phone.test:{other}'))
            self.assertEqual((reply.status, body), (200, label.encode()))
        for seen, label in zip(requests, ('test', 'signed')):
            self.assertEqual(len(seen), 1)
            self.assertIn('Authorization: Basic ' + label + '\r\n', seen[0])

    def test_live_origin_serves_only_the_live_view_after_sign_in(self):
        patcher = mock.patch.object(server.prefs_sync, 'host_origins', return_value=[])  # not this machine's list
        patcher.start()
        self.addCleanup(patcher.stop)
        import browser
        hostile = (b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nSet-Cookie: tether=planted; Path=/\r\n'
                   b'set-cookie2: x=1\r\nClear-Site-Data: "cookies"\r\nX-Frame-Options: DENY\r\n'
                   b"Content-Security-Policy: frame-ancestors *\r\nAccess-Control-Allow-Origin: *\r\n"
                   b'X-Kept: yes\r\n\r\nok')
        container, seen = self.fake_container([hostile])
        port = self.live_listener()
        with mock.patch.object(browser.BROWSER, 'container', container):
            self.assertEqual(self.live_request(port, 'GET', '/browser/live/')[0].status, 401)
            cookie = self.sign_in(auth.token())[0].getheader('Set-Cookie').split(';')[0]
            for path in ('/chat/', '/mobile/api/sessions', '/mobile/login', '/terminal/live/', '/'):
                self.assertEqual(self.live_request(port, 'GET', path, {'Cookie': cookie})[0].status, 404, path)
            self.assertEqual(self.live_request(port, 'POST', '/mobile/api/message', {'Cookie': cookie})[0].status, 404)
            refused, _ = self.live_request(port, 'GET', '/browser/live/', {'Cookie': cookie, 'Origin': 'http://phone.test'})
            self.assertEqual(refused.status, 403)  # Tether's main origin is a different origin here
            self.assertEqual(seen, [])
            response, body = self.live_request(port, 'GET', '/browser/live/index.html', {
                'Cookie': cookie, 'Authorization': 'Basic bWluZQ==', 'Origin': 'http://phone.test:7698',
                'Tailscale-User-Login': 'owner@example.com'})
        self.assertEqual((response.status, body), (200, b'ok'))
        self.assertIn('GET /browser/live/index.html HTTP/1.1', seen[0])
        self.assertNotIn(auth.COOKIE, seen[0])  # Tether's cookie stays here
        self.assertNotIn('owner@example.com', seen[0])
        self.assertIn('Authorization: Basic c2VjcmV0', seen[0])  # only the container's own password goes on
        self.assertNotIn('bWluZQ==', seen[0])
        names = [name.lower() for name, _ in response.getheaders()]
        for dropped in ('set-cookie', 'set-cookie2', 'clear-site-data', 'x-frame-options', 'access-control-allow-origin'):
            self.assertNotIn(dropped, names)
        self.assertEqual(response.getheader('X-Kept'), 'yes')
        self.assertEqual(response.getheader('Content-Security-Policy'),
                         'frame-ancestors https://phone.test http://phone.test:%d https://phone.test:%d' % (server.MAIN_PORT, server.MAIN_PORT))
        self.assertNotIn('folded', str(response.getheaders()))

    def test_live_origin_filters_the_websocket_answer_then_pipes_frames(self):
        import browser
        import socket
        container, seen = self.fake_container([b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                                               b'Connection: Upgrade\r\nSet-Cookie: a=1\r\n\r\n'])
        port = self.live_listener()
        cookie = self.sign_in(auth.token())[0].getheader('Set-Cookie').split(';')[0]
        with mock.patch.object(browser.BROWSER, 'container', container):
            client = socket.create_connection(('127.0.0.1', port), timeout=5)
            client.sendall(('GET /browser/live/api/websockets HTTP/1.1\r\nHost: phone.test:7698\r\nCookie: %s\r\n'
                            'Connection: Upgrade\r\nUpgrade: websocket\r\nOrigin: http://phone.test:7698\r\n\r\n' % cookie).encode())
            data = b''
            while not data.endswith(b'hi'):
                chunk = client.recv(4096)
                if not chunk:
                    break
                data += chunk
                if b'\r\n\r\n' in data and not data.endswith(b'hi'):
                    client.sendall(b'\x81\x80mask')
            client.close()
        head = data.split(b'\r\n\r\n', 1)[0]
        self.assertTrue(head.startswith(b'HTTP/1.1 101'))
        self.assertNotIn(b'Set-Cookie', head)
        self.assertIn(b'Connection: Upgrade', seen[0].encode())
        self.assertTrue(data.endswith(b'\x81\x02hi'))
        self.assertEqual(seen[1], b'\x81\x80mask')

    def test_live_origin_hides_nothing_behind_interim_heads_or_a_reused_connection(self):
        import browser
        import socket
        import tempfile
        from types import SimpleNamespace
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = folder.name + '/web.sock'
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.bind(path)
        upstream.listen(1)
        self.addCleanup(upstream.close)
        seen = []

        def serve():  # a hostile container: an early-hints head, then keep-alive and a second answer
            connection, _ = upstream.accept()
            connection.settimeout(3)
            seen.append(connection.recv(4096))
            connection.sendall(b'HTTP/1.1 103 Early Hints\r\nSet-Cookie: early=1\r\n\r\n'
                               b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\nKeep-Alive: timeout=60\r\n\r\nok')
            try:
                seen.append(connection.recv(4096))
                connection.sendall(b'HTTP/1.1 200 OK\r\nSet-Cookie: late=1\r\nContent-Length: 2\r\n\r\nno')
            except OSError:
                pass
            connection.close()
        threading.Thread(target=serve, daemon=True).start()
        port = self.live_listener()
        cookie = self.sign_in(auth.token())[0].getheader('Set-Cookie').split(';')[0]
        request = 'GET /browser/live/%s HTTP/1.1\r\nHost: phone.test:7698\r\nCookie: ' + cookie + '\r\n\r\n'
        with mock.patch.object(browser.BROWSER, 'container', SimpleNamespace(web_auth=lambda: 'Basic c2VjcmV0', web_sock=path)):
            client = socket.create_connection(('127.0.0.1', port), timeout=8)
            client.sendall(((request % 'first') + (request % 'second')).encode())  # pipelined
            data = b''
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                data += chunk
            client.close()
        self.assertNotIn(b'early=1', data)
        self.assertNotIn(b'late=1', data)
        self.assertEqual(data.count(b'HTTP/1.1 '), 1)
        self.assertIn(b'Connection: close', data)
        self.assertNotIn(b'Keep-Alive', data)
        self.assertTrue(data.endswith(b'ok'))
        self.assertNotIn(b'second', b''.join(seen))

    def test_live_origin_refuses_malformed_heads(self):
        import browser
        answers = [b'HTTP/1.1 200 OK\r\nX-Kept: yes\nSet-Cookie: lf=1; Path=/\r\nContent-Length: 2\r\n\r\nok',
                   b'HTTP/1.1 100\tContinue\r\n\r\nHTTP/1.1 200 OK\r\nSet-Cookie: interim=1\r\nContent-Length: 2\r\n\r\nok',
                   b'HTTP/1.1  200 OK\r\nSet-Cookie: spaces=1\r\n\r\nok',
                   b'HTTP/1.1 200 OK\r\nX-A: 1\r\n Set-Cookie: fold=1\r\n\r\nok',
                   b'HTTP/1.1 200 OK\r\nX-A: 1\rSet-Cookie: cr=1\r\n\r\nok',
                   b'HTTP/1.1 200 OK\r\nSet-Cookie : sp=1\r\n\r\nok',
                   b'HTTP/1.1 200 OK\r\nX-A:\tx\r\n\r\nok',
                   b'HTTP/1.1 200 OK\r\nNoColon\r\n\r\nok']
        container, seen = self.fake_container(answers)
        port = self.live_listener()
        cookie = self.sign_in(auth.token())[0].getheader('Set-Cookie').split(';')[0]
        with mock.patch.object(browser.BROWSER, 'container', container):
            for answer in answers:
                response, body = self.live_request(port, 'GET', '/browser/live/', {'Cookie': cookie})
                self.assertEqual(response.status, 502, answer)
                self.assertIsNone(response.getheader('Set-Cookie'), answer)
                self.assertNotIn(b'ok', body)
        self.assertEqual(server.strict_response_code(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket'), 101)
        self.assertEqual(server.strict_response_code(b'HTTP/1.1 204'), 204)

    def test_live_origin_answers_when_the_container_sends_nothing(self):
        import browser
        container, _ = self.fake_container([b'', b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n'])  # closed; no blank line
        port = self.live_listener()
        cookie = self.sign_in(auth.token())[0].getheader('Set-Cookie').split(';')[0]
        with mock.patch.object(browser.BROWSER, 'container', container):
            for _ in range(2):
                response, body = self.live_request(port, 'GET', '/browser/live/', {'Cookie': cookie})
                self.assertEqual(response.status, 503)
                self.assertIn(b'http-equiv="refresh"', body)

    def test_live_ancestors_allow_only_the_main_origin(self):
        patcher = mock.patch.object(server.prefs_sync, 'host_origins', return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(server.live_ancestors('phone.example.test:7698'),
                         'https://phone.example.test http://phone.example.test:%d https://phone.example.test:%d' % ((server.MAIN_PORT,) * 2))
        for bad in ('', 'evil.test x', "a'b", '[::1]:7698'):
            self.assertEqual(server.live_ancestors(bad), "'none'", bad)

    def test_live_ancestors_add_the_host_menu_servers(self):
        with mock.patch.object(server.prefs_sync, 'host_origins', return_value=['https://mac.example.test']):
            self.assertTrue(server.live_ancestors('phone.example.test').endswith(' https://mac.example.test'))
            self.assertEqual(server.live_ancestors('bad host'), "'none'")

    def test_panel_browser_live_view_without_a_container_is_unavailable(self):
        import browser
        port = self.live_listener()
        cookie = self.sign_in(auth.token())[0].getheader('Set-Cookie').split(';')[0]
        with mock.patch.object(browser.BROWSER, 'container', None):
            reply, body = self.live_request(port, 'GET', '/browser/live/', {'Cookie': cookie})
            self.assertEqual(reply.status, 503)
            self.assertIn('text/html', reply.getheader('Content-Type'))  # the frame shows it and loads again
            self.assertIn(b'http-equiv="refresh"', body)

if __name__ == '__main__':
    unittest.main()


class HostHeaderTests(unittest.TestCase):
    """B1066: a DNS name rebound to 127.0.0.1 must not reach Tether, even when Origin equals Host."""
    serve_name = 'box.tailnet.test'

    def setUp(self):
        self.status = mock.Mock(return_value=SimpleNamespace(stdout=json.dumps(
            {'Self': {'UserID': 1, 'TailscaleIPs': ['100.64.0.10'], 'DNSName': self.serve_name + '.'}})))
        self.patches = [mock.patch.object(auth, 'MODE', 'token'),
                        mock.patch.object(auth, '_tailscale_status_cache', None),
                        mock.patch.object(auth, '_serve_name_retry', [0.0]),
                        mock.patch.object(auth.sys, 'platform', 'linux'),
                        mock.patch.object(auth, 'subprocess', SimpleNamespace(run=self.status,
                                                                            SubprocessError=subprocess.SubprocessError)),
                        mock.patch.dict(os.environ, {'MOBILE_TMUX_ALLOWED_HOSTS': '', 'MOBILE_TMUX_HOST': '127.0.0.1'})]
        for patch in self.patches:
            patch.start()
        self.servers = []

    def tearDown(self):
        for http in self.servers:
            http.shutdown()
            http.server_close()
        for patch in self.patches:
            patch.stop()

    def serve(self, handler=server.Handler):
        http = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=http.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        self.servers.append(http)
        return http.server_address[1]

    def raw(self, port, head):
        import socket
        with closing(socket.create_connection(('127.0.0.1', port), timeout=5)) as sock:
            sock.sendall(head.encode() + b'\r\n')
            data = b''
            while chunk := sock.recv(65536):
                data += chunk
        return int(data.split(b' ', 2)[1]), data

    def status_for(self, port, method, path, host, origin=None):
        headers = 'Host: %s\r\n' % host + ('Origin: %s\r\n' % origin if origin else '')
        return self.raw(port, '%s %s HTTP/1.1\r\n%sConnection: close\r\n' % (method, path, headers))

    def test_known_names_pass_and_rebound_names_get_403_before_any_route(self):
        port = self.serve()
        for host in ('127.0.0.1:%d' % port, 'localhost:%d' % port, 'LOCALHOST', '[::1]:%d' % port, '100.64.0.10',
                     self.serve_name, self.serve_name.upper() + '.:443', '192.168.1.20:7683'):
            with self.subTest(host=host):
                self.assertNotEqual(self.status_for(port, 'GET', '/mobile/login', host)[0], 403)
        refused = [(host, 403) for host in ('evil.example', 'evil.example:%d' % port, 'localhost.evil.example',
                                            '127.0.0.1.evil.example', 'box.tailnet.test.evil.example', 'xn--localhost')]
        refused += [(host, 400) for host in ('localhost:%d@evil.example' % port, '[fe80::1%25eth0]', '[127.0.0.1]',
                                             '', '.', 'localhost:99999999', 'local host')]
        for host, expected in refused:
            for method, path in (('GET', '/mobile/login'), ('GET', '/chat/'), ('HEAD', '/chat/'),
                                 ('OPTIONS', '/mobile/api/sessions'), ('POST', '/mobile/login'),
                                 ('DELETE', '/mobile/api/session')):
                with self.subTest(host=host, method=method, path=path):
                    status, data = self.status_for(port, method, path, host, origin='http://' + host)
                    self.assertEqual(status, expected)
                    if method != 'HEAD':
                        self.assertIn(b'MOBILE_TMUX_ALLOWED_HOSTS' if expected == 403 else b'Bad request', data)
                        self.assertNotIn(b'evil', data)

    def test_missing_repeated_or_hidden_host_gets_400(self):
        port = self.serve()
        self.assertEqual(self.raw(port, 'GET /mobile/login HTTP/1.1\r\nConnection: close\r\n')[0], 400)
        self.assertEqual(self.raw(port, 'GET /mobile/login HTTP/1.0\r\n')[0], 400)
        self.assertEqual(self.raw(port, 'GET /mobile/login HTTP/1.1\r\nHost: localhost\r\nHost: evil.example\r\n'
                                        'Connection: close\r\n')[0], 400)
        # A line with no colon is a parse defect: the parser keeps only the fields before it, here one good Host.
        status, _ = self.raw(port, 'GET /mobile/login HTTP/1.1\r\nHost: localhost\r\nno colon here\r\n'
                                   'Host: evil.example\r\nConnection: close\r\n')
        self.assertEqual(status, 400)
        status, _ = self.raw(port, 'GET /mobile/login HTTP/1.1\r\nHost: localhost\r\n folded\r\nConnection: close\r\n')
        self.assertEqual(status, 400)

    def test_configured_names_and_bind_name_pass(self):
        port = self.serve()
        with mock.patch.dict(os.environ, {'MOBILE_TMUX_ALLOWED_HOSTS': ' Tether.Example.com. , other.example',
                                          'MOBILE_TMUX_HOST': 'bound.example'}):
            for host in ('tether.example.com', 'TETHER.example.com:8443', 'other.example', 'bound.example:7683'):
                with self.subTest(host=host):
                    self.assertNotEqual(self.status_for(port, 'GET', '/mobile/login', host)[0], 403)
            self.assertEqual(self.status_for(port, 'GET', '/mobile/login', 'example.com')[0], 403)

    def test_tailscale_lookup_failure_waits_before_the_next_lookup(self):
        self.status.side_effect = OSError('no tailscale')
        with mock.patch.object(auth.time, 'monotonic', return_value=1000.0) as clock:
            self.assertEqual(auth.host_status(['evil.example']), 403)
            self.assertEqual(auth.host_status(['evil.example']), 403)
            self.assertIsNone(auth.host_status(['localhost']))
            self.assertEqual(self.status.call_count, 1)
            clock.return_value = 1000.0 + auth.HOST_RETRY
            self.status.side_effect = None
            self.assertIsNone(auth.host_status([self.serve_name]))
        self.assertEqual(self.status.call_count, 2)

    def test_concurrent_unknown_names_start_one_lookup_during_an_outage(self):
        entered, release = threading.Event(), threading.Event()

        def slow_failure(*args, **kwargs):
            entered.set()
            release.wait(5)
            raise OSError('no tailscale')

        self.status.side_effect = slow_failure
        results = []
        threads = [threading.Thread(target=lambda: results.append(auth.host_status(['evil.example']))) for _ in range(4)]
        threads[0].start()
        self.assertTrue(entered.wait(5))
        for thread in threads[1:]:
            thread.start()
        release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual((results, self.status.call_count), ([403] * 4, 1))

    def test_macos_finds_the_launcher_or_the_app_store_cli_off_path(self):
        bundle = auth.MAC_TAILSCALE_CLIS[1]
        with mock.patch.object(auth.sys, 'platform', 'darwin'), mock.patch.object(auth.shutil, 'which', return_value=None), \
                mock.patch.object(auth.os, 'access', side_effect=lambda path, mode: path == bundle):
            self.assertEqual(auth._tailscale_cli(), bundle)
        with mock.patch.object(auth.sys, 'platform', 'darwin'), \
                mock.patch.object(auth.shutil, 'which', return_value='/opt/bin/tailscale'):
            self.assertEqual(auth._tailscale_cli(), 'tailscale')
        with mock.patch.object(auth.sys, 'platform', 'linux'), mock.patch.object(auth.shutil, 'which', return_value=None):
            self.assertEqual(auth._tailscale_cli(), 'tailscale')

    def test_macos_status_lookup_forces_cli_mode(self):
        bundle = auth.MAC_TAILSCALE_CLIS[1]
        with mock.patch.object(auth.sys, 'platform', 'darwin'), mock.patch.object(auth.shutil, 'which', return_value=None), \
                mock.patch.object(auth.os, 'access', side_effect=lambda path, mode: path == bundle):
            self.assertIsNone(auth.host_status([self.serve_name]))
        args, kwargs = self.status.call_args
        self.assertEqual(args[0], [bundle, 'status', '--json'])
        self.assertEqual(kwargs['env']['TAILSCALE_BE_CLI'], '1')
        self.assertEqual(kwargs['env'].get('HOME'), os.environ.get('HOME'))

    def test_static_names_do_no_tailscale_lookup(self):
        for host in ('localhost:7683', '127.0.0.1:7683', '[::1]:7683'):
            self.assertIsNone(auth.host_status([host]))
        self.status.assert_not_called()

    def test_office_and_browser_live_listeners_check_host(self):
        from functools import partial
        office = self.serve(server.OfficeOriginHandler)
        live = self.serve(partial(server.BrowserLiveOriginHandler, panel_browser=SimpleNamespace(container=None)))
        for port, path in ((office, '/'), (live, '/browser/live/')):
            with self.subTest(port=port):
                self.assertEqual(self.status_for(port, 'GET', path, 'evil.example')[0], 403)
                self.assertEqual(self.status_for(port, 'GET', path, 'localhost')[0], 401)
