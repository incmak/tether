"""CLI-owned sign-in, isolated from the user's tmux server. No transcript leaves this module."""
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from urllib.parse import urlsplit

import accounts
import paths
import saved_accounts

HOSTS = {'claude': {'claude.ai', 'claude.com', 'platform.claude.com', 'anthropic.com', 'console.anthropic.com'},
         'codex': {'auth.openai.com', 'chatgpt.com', 'openai.com'}}
ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))')
LIMIT = 600
URL_PART = re.compile(r"^[A-Za-z0-9%._~:/?#\[\]@!$&'()*+,;=-]+$")
CODE_ERROR = re.compile(r'invalid (?:authentication |authorization |sign.in )?code|code (?:is )?(?:invalid|expired)|authentication failed|sign.in failed', re.I)
CLEANUP_ERROR = 'Tether could not delete the last sign-in folder. Try Clean up again.'


def agent_name(agent):
    if not isinstance(agent, str) or agent not in HOSTS:
        raise ValueError('Select Claude or Codex.')
    return agent


def plain(value, maximum, label):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(unicodedata.category(c).startswith('C') for c in value):
        raise ValueError(f'{label} must contain 1–{maximum} characters and no control characters.')
    return value


def command(agent, method=None, email=None):
    agent_name(agent)
    if agent == 'codex':
        if method is not None or email is not None:
            raise ValueError('Codex uses device sign-in without a method or email.')
        return ['codex', 'login', '--device-auth']
    method = 'claudeai' if method is None else method
    if method not in ('claudeai', 'console', 'sso'):
        raise ValueError('Select Claude subscription, Anthropic Console, or SSO.')
    result = ['claude', 'auth', 'login', '--' + method]
    if email is not None and email != '':
        result += ['--email', plain(email, 320, 'Email')]
    return result


def parse_screen(agent, screen):
    agent_name(agent)
    screen = ANSI.sub('', screen)
    url = None
    lines = screen.splitlines()
    for index, line in enumerate(lines):
        match = re.search(r'https://[^\s<>\x00-\x1f]+', line)
        if not match:
            continue
        candidate = match.group()
        # Some CLI versions print separate lines, not terminal soft wraps (-J).
        for more in lines[index + 1:]:
            if not URL_PART.fullmatch(more.strip()):
                break
            candidate += more.strip()
        candidate = candidate.rstrip(').,;\'"')
        try:
            parts = urlsplit(candidate)
            if parts.hostname in HOSTS[agent] and not parts.username and not parts.password and parts.port in (None, 443):
                url = candidate
                break
        except ValueError:
            pass
    # Device codes are displayed alone or after a label; never return arbitrary terminal text.
    # Codex 0.165 prints "2. Enter this one-time code" and the code on the same or the next line.
    code = re.search(r'(?i)one-time\s+code\b.{0,160}?\b([A-Z0-9]{3,10}(?:-[A-Z0-9]{3,10}){1,3})\b', ' '.join(screen.split())) if agent == 'codex' else None
    return {'url': url, 'user_code': code.group(1) if code else None}


def empty(phase='idle', message='', *, home=None, account=None):
    return {'phase': phase, 'url': None, 'user_code': None, 'message': message, 'account': account,
            'cleanup': bool(home) and phase != 'saving'}


RUNNING = ('waiting_browser', 'waiting_code')


def public(flow):
    """The state the UI sees. Cleanup is pending while a finished flow still holds a folder or a tmux target."""
    state = dict(flow['state'])
    state['cleanup'] = state['phase'] in ('idle', 'done', 'failed') and bool(flow['home'] or flow['session'])
    return state


class LoginRunner:
    def __init__(self, *, save=saved_accounts.add_from_home):
        self.socket = 'tether-login-' + uuid.uuid4().hex
        self.flows = {}
        self.lock = threading.RLock()
        self.save = save

    def sweep(self):
        with self.lock:
            owned = {os.path.abspath(flow['home']) for flow in self.flows.values() if flow['home']}
            for child in (paths.CACHE / 'login-homes').glob('login-*'):
                match = re.fullmatch(r'login-([1-9][0-9]{0,9})-[A-Za-z0-9_-]+', child.name)
                if not match or child.is_symlink() or not child.is_dir():
                    continue
                pid = int(match[1])
                if pid == os.getpid():
                    if os.path.abspath(child) in owned:
                        continue
                else:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        pass
                    except (PermissionError, OverflowError):
                        continue
                    else:
                        continue
                shutil.rmtree(child, ignore_errors=True)

    def tmux(self, *args, missing_ok=False):
        env = dict(os.environ)
        env.pop('TMUX', None)
        try:
            result = subprocess.run([paths.TMUX, '-L', self.socket, '-f', '/dev/null', *args],
                                    capture_output=True, text=True, timeout=5, env=env)
        except (OSError, UnicodeError, subprocess.SubprocessError):
            raise RuntimeError('Could not reach the login session.') from None
        if result.returncode:
            if missing_ok and re.search(r"can't find session|no server running|No such file or directory", result.stderr or ''):
                return ''
            raise RuntimeError('Could not reach the login session.')
        return result.stdout.strip()

    def start(self, agent, method=None, email=None, mode=None):
        if mode not in (None, 'add'):
            raise ValueError('Select a sign-in mode.')
        argv = command(agent, method, email)
        with self.lock:
            old = self.flows.get(agent)
            if old and old['state']['phase'] == 'saving':
                raise ValueError('Tether is saving a new account. Try again in a moment.')
            if old and old['session'] and old['state']['phase'] == 'failed':
                raise ValueError('Tether could not stop the last sign-in. Try Clean up again.')
            if old and old['session']:
                raise ValueError('A sign-in is already active. Cancel it before starting again.')
            if old and old['home']:
                if not self.remove_home(old):
                    raise ValueError(CLEANUP_ERROR)
                old['state'] = empty('idle', 'Cleaned up.')
            tool = saved_accounts.binary()
            if mode == 'add' and not tool:
                raise ValueError('ccswap is not installed on the server any more. Reload Plan usage.')
            home = None
            env = ['env', 'BROWSER=true']
            if tool:
                if agent == 'claude' and method == 'console':
                    raise ValueError('Anthropic Console sign-in makes an API key. Use Add with a token or API key instead.')
                # Codex 0.172 revokes the existing login before device sign-in. Give it a private home.
                parent = paths.CACHE / 'login-homes'
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                home = tempfile.mkdtemp(prefix=f'login-{os.getpid()}-', dir=parent)
                env.append(f'{saved_accounts.LOGIN_HOME_ENV[agent]}={home}')
                if agent == 'codex':
                    argv += ['-c', 'cli_auth_credentials_store="file"']
            # Set remain-on-exit before exec, so an early CLI failure still has a reliable exit status.
            setup = shlex.join([paths.TMUX, '-L', self.socket, 'set-option', '-p', 'remain-on-exit', 'on'])
            script = setup + ' && exec ' + shlex.join([*env, *argv])
            name = 'tether-login-' + agent
            flow = {'session': None, 'home': home, 'deadline': time.monotonic() + LIMIT,
                    'state': empty('waiting_browser', 'Starting sign-in…', home=home), 'submitted': False}
            try:
                session = self.tmux('new-session', '-d', '-P', '-F', '#{session_id}', '-s', name,
                                    '-x', '300', '-y', '60', script)
                if not re.fullmatch(r'\$\d+', session):
                    raise RuntimeError('Could not create the login session.')
                flow['session'] = session
                try:
                    threading.Thread(target=self.watch, args=(agent, flow), daemon=True, name='login-' + agent).start()
                except Exception:
                    raise RuntimeError('Could not start the login watcher.') from None
            except RuntimeError:
                # Keep the session target and the folder until tmux confirms the stop and the delete works.
                target = flow['session'] or '=' + name
                try:
                    self.tmux('kill-session', '-t', target, missing_ok=True)
                except RuntimeError:
                    flow['session'] = target
                else:
                    flow['session'] = None
                if flow['session'] or not self.remove_home(flow):
                    message = 'Could not start sign-in. Clean up, then try again.'
                    flow['state'] = dict(empty('failed', message, home=flow['home']), cleanup=True)
                    self.flows[agent] = flow
                    raise RuntimeError(message) from None
                raise
            self.flows[agent] = flow
            return public(flow)

    @staticmethod
    def remove_home(flow):
        if flow['home']:
            try:
                shutil.rmtree(flow['home'])
            except FileNotFoundError:
                if os.path.lexists(flow['home']):
                    return False
            except OSError:
                return False
            flow['home'] = None
        return True

    def finish(self, flow, phase, message, account=None):
        if flow['session']:
            self.tmux('kill-session', '-t', flow['session'], missing_ok=True)
            flow['session'] = None
        if phase != 'saving' and not self.remove_home(flow):
            if phase == 'idle':
                phase, message = 'failed', CLEANUP_ERROR
            else:
                message += ' Clean up to finish.'
        flow['state'] = empty(phase, message, home=flow['home'], account=account)

    def update(self, agent, flow):
        # Only a running sign-in is read. A failed flow can still hold a tmux target for Clean up: never read it or send it keys.
        if not flow['session'] or flow['state']['phase'] not in RUNNING:
            return
        if time.monotonic() >= flow['deadline']:
            self.finish(flow, 'failed', 'Sign-in timed out after 10 minutes. Try again.')
            return
        target = flow['session'] + ':0.0'
        dead = self.tmux('display-message', '-p', '-t', target, '#{pane_dead}:#{pane_dead_status}')
        if dead.startswith('1:'):
            success = dead == '1:0'
            if success and flow['home']:
                self.finish(flow, 'saving', 'Saving the account…')
            else:
                self.finish(flow, 'done' if success else 'failed', 'Signed in.' if success else 'Sign-in failed. Try again.',
                            getattr(accounts, agent)() if success else None)
            return
        # Only the visible Claude pane can authorize input. Keep history for Codex's device code.
        history = ('-S', '-200') if agent == 'codex' else ()
        screen = self.tmux('capture-pane', '-p', '-J', *history, '-t', target)
        if flow['submitted']:
            if CODE_ERROR.search(screen):
                self.finish(flow, 'failed', 'Sign-in code failed. Start sign-in again.')
            return
        parsed = parse_screen(agent, screen)
        flow['state'].update({key: value or flow['state'][key] for key, value in parsed.items()})
        phase, message = 'waiting_browser', 'Waiting for the CLI sign-in link…'
        if agent == 'claude':
            prompt = ANSI.sub('', screen).rstrip().rpartition('\n')[2].strip()
            if parsed['url'] and prompt == 'Paste code here if prompted >':
                phase, message = 'waiting_code', 'Open the sign-in link, then paste the code here.'
        elif flow['state']['url']:
            message = 'Open the sign-in link and enter the device code.'
        flow['state'].update(phase=phase, message=message)

    def watch(self, agent, flow):
        while True:
            with self.lock:
                try:
                    self.update(agent, flow)
                except RuntimeError:
                    # Keep ownership until cleanup succeeds; never expose subprocess output.
                    try:
                        self.finish(flow, 'failed', 'The login session stopped. Try again.')
                    except RuntimeError:
                        flow['state'] = empty('failed', 'Could not close the login session. Clean up to retry.', home=flow['home'])
                if flow['state']['phase'] == 'saving':
                    home = flow['home']
                    break
                # A finished flow that still holds a target belongs to Clean up, not to this watcher.
                if not flow['session'] or flow['state']['phase'] not in RUNNING or time.monotonic() >= flow['deadline'] + 5:
                    return
            time.sleep(.5)
        try:
            result = self.save(agent, home)
        except Exception:  # noqa: BLE001  Any error must end `saving`, or no sign-in can start until a restart.
            result = 'failed', 'Could not finish saving the account. Load the saved accounts to check.', None
        with self.lock:
            self.finish(flow, *result)

    def state(self, agent):
        agent_name(agent)
        with self.lock:
            return public(self.flows[agent]) if agent in self.flows else empty()

    def code(self, agent, code):
        agent_name(agent)
        code = plain(code, 2000, 'Code')
        with self.lock:
            flow = self.flows.get(agent)
            if agent != 'claude' or not flow or not flow['session']:
                raise ValueError('No Claude sign-in is waiting for a code.')
            self.update(agent, flow)
            if flow['state']['phase'] != 'waiting_code':
                raise ValueError('The login session is not waiting for a code.')
            target = flow['session'] + ':0.0'
            self.tmux('send-keys', '-t', target, '-l', '--', code)
            self.tmux('send-keys', '-t', target, 'Enter')
            flow['submitted'] = True
            flow['state'].update(phase='waiting_browser', message='Checking the sign-in code…')
            return public(flow)

    def cancel(self, agent):
        agent_name(agent)
        with self.lock:
            flow = self.flows.get(agent)
            if flow:
                if flow['state']['phase'] != 'saving':
                    self.finish(flow, 'idle', 'Cleaned up.' if flow['home'] else 'Sign-in cancelled.')
                return public(flow)
            return empty()


runner = LoginRunner()
