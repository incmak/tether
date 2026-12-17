"""B1532: the Antigravity CLI 1.5.32 URL chooser ("Allow access to this URL?") on captured screens.

agy asks it before an MCP tool opens a URL, with six rows. Tether answers row 1 (this step only) and row 4 (Deny) only,
and only on the chooser exactly as captured (fixtures/antigravity_1.5.32_url). It shares the MCP tool chooser's code
(test_agy_mcp_approval checks the key and redraw rules there); these tests check what differs. agy's screen shows only
the host, so Allow needs the URL from this agy process's own transcript, and the card shows that URL."""
import unittest_isolated  # noqa: F401

import json
from pathlib import Path
import re
import unittest

import antigravity
import push
import terminal_input as terminal
import test_agy_mcp_approval as mcp_tests
from test_agy_file_approval import screen


FOLDER = Path(__file__).with_name('fixtures') / 'antigravity_1.5.32_url'
QUESTION = 'Allow access to this URL?'
# Each captured chooser, the host it shows, and the call in the transcript at that moment (live, 1.5.32).
KNOWN = {
    'url_120': ('example.com', 'https://example.com'),
    'url_50': ('example.com', 'https://example.com'),
    'url_row4_50': ('example.com', 'https://example.com'),
    'url_row6_50': ('example.com', 'https://example.com'),
    'url_review_120': ('example.com', 'https://example.com'),
    'url_port_120': ('127.0.0.1:9', 'http://127.0.0.1:9/Path?q=1'),
    'url_subdomain_120': ('example.com', 'https://WWW.EXAMPLE.com:8443/a?x=1'),
    'url_idn_120': ('xn--bcher-kva.example', 'https://bücher.example/'),
    'url_tabs_120': ('bbc.co.uk', 'https://www.bbc.co.uk/news'),
    'url_two_first_120': ('example.com', 'https://example.com/a'),
    'url_two_second_120': ('example.com', 'https://example.com/b'),
}
CUT = 'url_short_120x14'  # the pane cut the "Browser action" title: read-only
VERSION = r'knows this question from Antigravity CLI 1\.5\.32'


def url_screen(name):
    return screen(name, FOLDER)


def url_record(url, tool='browser_navigate', **args):
    return mcp_tests.mcp_record('tether_browser', tool, **{'Arguments': json.dumps({'url': url}), **args})


# Each change makes a screen agy 1.5.32 did not draw: the card stays read-only, and no answer sends a key.
UNKNOWN = {
    'unknown footer hint': lambda text: text.replace('tab Amend', 'tab Amend · y allow', 1),
    'cut footer': lambda text: text.replace(' · tab Amend', '', 1),
    'unknown one-time row': lambda text: text.replace('1. Yes, allow access', '1. Yes, allow access to all sites', 1),
    'unknown deny row': lambda text: text.replace('4. No, deny access', '4. No, deny access and stop', 1),
    'rows swapped': lambda text: text.replace('1. Yes, allow access', '1. No, deny access', 1)
                                     .replace('4. No, deny access', '4. Yes, allow access', 1),
    'another host in a row': lambda text: re.sub(r"(5\. [^\n]*)'example\.com'", r"\1'example.org'", text, count=1),
    'another title': lambda text: text.replace('\nBrowser action\n', '\nMCP\n', 1),
    'no title': lambda text: text.replace('\nBrowser action\n', '\n\n', 1),
    'a whole URL as the host': lambda text: text.replace('\nexample.com\n', '\nhttps://example.com/a\n', 1),
    'a second request row': lambda text: text.replace('\nexample.com\n', '\nexample.com\nexample.org\n', 1),
    'the MCP question': lambda text: text.replace(QUESTION, terminal.AGY_MCP_QUESTION, 1),
    'row 4 split': lambda text: text.replace('4. No, deny access', '4. No, deny\naccess', 1),
    'five rows': lambda text: re.sub(r'\n[> ] 6\. [^\n]*(?:\n\S[^\n]*)?', '', text, count=1),
}


class UrlChooserParseTests(unittest.TestCase):
    def test_the_captured_chooser_has_deny_and_waits_for_the_transcript_to_allow(self):
        for name, (host, _) in KNOWN.items():
            with self.subTest(name=name):
                card = terminal.approval(url_screen(name), agent='antigravity')
                self.assertTrue(card['actionable'])
                self.assertEqual((card['_agy_chooser'], card['_agy_mcp_tool']), (QUESTION, host))
                self.assertEqual((card['_once'], card['_reject']), (None, 3))
                self.assertEqual(card['answers'], {'approve': None, 'reject': 4})
                self.assertTrue(card['showWhole'])
                self.assertEqual(card['text'], f'Site: {host}\n\n{QUESTION}')

    def test_each_unknown_variant_is_read_only(self):
        for base in ('url_120', 'url_50'):
            for change, make in UNKNOWN.items():
                with self.subTest(base=base, change=change):
                    text = make(url_screen(base))
                    self.assertNotEqual(text, url_screen(base))
                    self.assertFalse(terminal.approval(text, agent='antigravity')['actionable'])
        self.assertFalse(terminal.approval(url_screen(CUT), agent='antigravity')['actionable'])


class UrlHostTests(unittest.TestCase):
    def test_the_shown_host_names_the_url(self):
        for url, shown in (*((url, host) for host, url in KNOWN.values()), ('http://localhost:9/x', 'localhost:9'),
                           ('https://a.b.example.com/', 'example.com')):
            with self.subTest(url=url):
                self.assertTrue(terminal._agy_url_has_host(url, shown))

    def test_any_other_url_is_not_a_match(self):
        for url in ('https://example.org/', 'https://notexample.com/', 'https://example.com.evil.test/',
                    'https://evil.test/example.com', 'https://evil.test#.example.com', 'https://evil.test?.example.com',
                    'https://user@example.com/', 'https://example.com@evil.test/', 'https://evil.test\\.example.com/',
                    'https://evil.test\t.example.com/', ' https://example.com/', 'https://example.com/\u202ea',
                    'https://evil.test%2f.example.com/', 'https://evil.test／.example.com/', 'https://example.com:x/',
                    'file://example.com/etc', 'javascript:example.com', 'example.com', 'https:example.com', 'https://[::1',
                    'https://.example.com/', ''):
            with self.subTest(url=url):
                self.assertFalse(terminal._agy_url_has_host(url, 'example.com'))
        self.assertFalse(terminal._agy_url_has_host('http://localhost:90/', 'localhost:9'))
        self.assertFalse(terminal._agy_url_has_host('http://my.localhost:9/', 'localhost:9'))

    def test_the_url_comes_from_one_whole_argument_object(self):
        def read(arguments):
            return antigravity.pending_mcp_url({'record': url_record('', Arguments=arguments)})
        self.assertEqual(read('{"action":"new","url":"https://example.com/"}'), 'https://example.com/')
        for arguments in ('{"url":"https://example.com/"}\n<truncated 9 bytes>', '{"url":"https://exam', '{}', '[]', 'null',
                          '{"url":["https://example.com/"]}', '{"url":"https://example.com/","url":"https://evil.test/"}',
                          {'url': 'https://example.com/'}, None):
            with self.subTest(arguments=arguments):
                self.assertIsNone(read(arguments))


class UrlChooserKeyTests(mcp_tests.AgyPane):
    def card_of(self, name, url=None, text=None):
        self.entry['agent_version'] = '1.5.32'
        self.waits_on(url_record(url or KNOWN[name][1]))
        text = text or url_screen(name)
        shown = self.show(name, text)
        self.frames = self.frames_from(text, 1) if shown['actionable'] else [text]
        self.captures = 0
        return shown

    def test_the_card_shows_the_tool_and_the_url_and_offers_allow_and_deny_only(self):
        for name, (host, url) in KNOWN.items():
            with self.subTest(name=name):
                shown = self.card_of(name)
                self.assertEqual([option['id'] for option in shown['options']], [1, 4])
                self.assertEqual(shown['text'], f'MCP tool: tether_browser/browser_navigate\nSite: {host}\n'
                                                f'URL: {url}\n{QUESTION}')
                self.assertEqual(shown['screenKeys'], [])
                self.assertIsNone(push.quick_approval(shown))

    def test_a_long_url_is_cut_with_a_mark(self):
        # The long subdomain looks like another site, and the cut hides the end of the host: the Site row still names it.
        url = 'https://accounts.example.org.' + 'a' * 60 + '.' + 'b' * 60 + '.example.com/'
        shown = self.card_of('url_120', url)
        self.assertEqual(shown['text'], f'MCP tool: tether_browser/browser_navigate\nSite: example.com\n'
                                        f'URL: {url[:terminal.AGY_URL_SHOWN]}…\n{QUESTION}')
        self.assertEqual([option['id'] for option in shown['options']], [1, 4])

    def test_allow_and_deny_press_only_their_row(self):
        for name in ('url_120', 'url_50', 'url_review_120'):
            for answer, keys in (({'choice': 1}, ['Enter']), ({'action': 'approve'}, ['Enter']),
                                 ({'choice': 4}, ['Down', 'Down', 'Down', 'Enter'])):
                with self.subTest(name=name, answer=answer):
                    shown = self.card_of(name)
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                    self.assertEqual(self.keys, keys)

    def test_rows_that_change_permissions_take_no_key(self):
        shown = self.card_of('url_120')
        for choice in (2, 3, 5, 6):
            with self.subTest(choice=choice), self.assertRaisesRegex(RuntimeError, 'the site and its subdomains.*' + VERSION):
                terminal.respond_approval(self.entry, shown['id'], choice=choice, run=self.run_tmux)
        self.assertEqual(self.keys, [])

    def test_without_the_proof_the_card_offers_deny_only(self):
        for case, record in {
            'another host': url_record('https://example.org/'),
            'no url': url_record('', Arguments='{}'),
            'a command': mcp_tests.short_tests.record('curl https://example.com'),
            'a name the card cannot show': url_record('https://example.com', tool='browser\u202e'),
            'two calls': dict(url_record('https://example.com'), tool_calls=url_record('https://example.com')['tool_calls'] * 2),
        }.items():
            with self.subTest(case=case):
                self.card_of('url_120')
                self.waits_on(record)
                shown = self.show('url_120', url_screen('url_120'))
                self.assertEqual([option['id'] for option in shown['options']], [4])
                self.assertTrue(shown['text'].startswith('Site: example.com\n'))
                self.assertIn(terminal.AGY_HOST_UNCONFIRMED, shown['text'])
                for answer in ({'choice': 1}, {'action': 'approve'}):
                    with self.assertRaisesRegex(RuntimeError, 'cannot confirm this URL.*' + VERSION):
                        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])
                self.frames = self.frames_from(url_screen('url_120'), 1)
                terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
                self.assertEqual(self.keys, ['Down', 'Down', 'Down', 'Enter'])

    def test_an_old_card_does_not_answer_the_next_url(self):
        # One turn opens /a, then /b: agy draws the same chooser, and only the transcript differs (live, 1.5.32).
        for answer in ({'choice': 1}, {'choice': 4}):
            with self.subTest(answer=answer):
                old = self.card_of('url_two_first_120')
                with open(self.transcript, 'a') as log:
                    log.write(json.dumps({'type': 'GENERIC', 'content': 'done'}) + '\n'
                              + json.dumps(url_record('https://example.com/b')) + '\n')
                with self.assertRaisesRegex(RuntimeError, VERSION):
                    terminal.respond_approval(self.entry, old['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])
                self.assertNotEqual(self.show('url_two_second_120', url_screen('url_two_second_120'))['id'], old['id'])

    def test_no_raw_key_answers_the_chooser_and_the_refusal_names_it(self):
        # Before B1532 the refusal named agy's file question: both choosers say "Yes, allow access".
        texts = {name: url_screen(name) for name in (*KNOWN, CUT)}
        texts.update({change: make(url_screen('url_50')) for change, make in UNKNOWN.items() if change != 'the MCP question'})
        whole = url_screen('url_50')
        texts['question wraps'] = whole.replace(QUESTION, 'Allow access to\nthis URL?')
        texts['question scrolled off'] = whole[whole.index('> 1. '):]
        self.entry['agent_version'] = '1.5.32'
        for name, text in texts.items():
            for key in ('1', 'Enter', 'Escape', 'Down'):
                with self.subTest(name=name, key=key):
                    self.frames = [text]
                    with self.assertRaises(terminal.AntigravityHostKeyRefused) as refused:
                        terminal.require_antigravity_key_screen(self.entry, key, run=self.run_tmux)
                    self.assertRegex(str(refused.exception), 'Allow access to this URL.*' + VERSION)

    def test_an_unknown_variant_takes_no_answer(self):
        for change, make in UNKNOWN.items():
            with self.subTest(change=change):
                shown = self.card_of('url_120', text=make(url_screen('url_120')))
                self.assertFalse(shown['actionable'])
                for answer in ({'choice': 1}, {'choice': 4}, {'action': 'approve'}):
                    with self.assertRaises(RuntimeError):
                        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])


if __name__ == '__main__':
    unittest.main()
