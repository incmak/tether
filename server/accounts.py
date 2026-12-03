"""Which account each agent is signed in to: email and plan only. Never returns tokens."""
import base64
import json
from pathlib import Path

import paths


def read(path):
    try:
        return as_dict(json.loads(Path(path).read_text()))
    except (OSError, ValueError):
        return {}


def as_dict(value):
    return value if isinstance(value, dict) else {}


def claude(home=None):
    config, credentials = (paths.HOME, paths.CLAUDE) if home is None else (Path(home), Path(home))
    account = as_dict(read(config / '.claude.json').get('oauthAccount'))
    oauth = as_dict(read(credentials / '.credentials.json').get('claudeAiOauth'))
    tier = str(oauth.get('rateLimitTier') or '')
    plan = str(oauth.get('subscriptionType') or '').capitalize()
    plan += ' 20x' if '20x' in tier else ' 5x' if '5x' in tier else ''
    email = account.get('emailAddress')
    if isinstance(email, str) and email.strip():
        return {'email': email, 'plan': plan.strip() or None}


def codex(home=None):
    directory = paths.CODEX if home is None else Path(home)
    token = as_dict(read(directory / 'auth.json').get('tokens')).get('id_token')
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
