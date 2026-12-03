"""Which account each agent is signed in to: email and plan only. Never returns tokens."""
import base64
import json
import os
from pathlib import Path
import tomllib

import paths


def read(path):
    try:
        return as_dict(json.loads(Path(path).read_text()))
    except (OSError, ValueError):
        return {}


def as_dict(value):
    return value if isinstance(value, dict) else {}


def claude_homes(home=None):
    if home is None:
        home = os.environ.get('CLAUDE_CONFIG_DIR') or None
    return (Path(home), Path(home)) if home is not None else (paths.HOME, paths.CLAUDE)


def codex_home(home=None):
    if home is not None:
        return Path(home)
    configured = os.environ.get('CODEX_HOME')
    return Path(os.path.expanduser(configured)) if configured else paths.CODEX


def codex_file_store(home):
    config = home / 'config.toml'
    try:
        config.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        with config.open('rb') as file:
            return tomllib.load(file).get('cli_auth_credentials_store', 'file') == 'file'
    except (OSError, ValueError):
        return False


def live_login_empty(agent):
    if agent == 'claude':
        config, credentials = claude_homes()
        files = (config / '.claude.json', credentials / '.credentials.json', credentials / '.config.json')
    else:
        home = codex_home()
        if not codex_file_store(home):
            return False
        files = (home / 'auth.json',)
    for file in files:
        try:
            file.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def claude(home=None):
    config, credentials = claude_homes(home)
    account = as_dict(read(config / '.claude.json').get('oauthAccount'))
    oauth = as_dict(read(credentials / '.credentials.json').get('claudeAiOauth'))
    tier = str(oauth.get('rateLimitTier') or '')
    plan = str(oauth.get('subscriptionType') or '').capitalize()
    plan += ' 20x' if '20x' in tier else ' 5x' if '5x' in tier else ''
    email = account.get('emailAddress')
    if isinstance(email, str) and email.strip():
        return {'email': email, 'plan': plan.strip() or None}


def codex(home=None):
    token = as_dict(read(codex_home(home) / 'auth.json').get('tokens')).get('id_token')
    token = token.split('.') if isinstance(token, str) else []
    if len(token) < 2:
        return None
    try:
        claims = as_dict(json.loads(base64.urlsafe_b64decode(token[1] + '=' * (-len(token[1]) % 4))))
    except ValueError:
        return None
    plan = as_dict(claims.get('https://api.openai.com/auth')).get('chatgpt_plan_type')
    email = claims.get('email')
    if isinstance(email, str) and email.strip():
        return {'email': email, 'plan': plan.capitalize() if isinstance(plan, str) and plan else None}


def summary():
    return {'claude': claude(), 'codex': codex()}
