"""What a fresh Claude chat knows about the chat that /clear ended in the same direct tab (B2011).

Tether writes a short brief of the old chat, with no model call: its goal, its latest messages and where its transcript
is. The tab's host adds the brief to the system prompt of the new chat, so "go" continues the work. The file carries the
new chat's id, so a restart of the tab gives the chat the same brief again."""
import json
import os
import re
import time
from uuid import uuid4

import paths
from call_settings import write_private_json

GOAL, LAST_REPLY, MESSAGE, TOTAL = 3000, 4000, 700, 12000  # characters
SHORT = 3  # words: a first message this short ("go", "continue please") is not a goal
KEEP = 60 * 24 * 60 * 60
CHAT_ID = re.compile(r'[0-9A-Za-z][0-9A-Za-z-]{7,80}')
COMMAND = re.compile(r'/(?:clear|reset|new)(?!\S)')  # what the adapter refuses as a clear
INTRO = """The user typed /clear in this tab, so this is a new chat. You cannot see the earlier chat. Tether made this record of it.

- If the user's first message is short and names no new task, for example "go", "continue" or "resume", carry on with the
  earlier work from where it stopped. Do not ask what to continue. First read the checkpoint or handoff file that the
  record names, or the end of the earlier transcript, when you need more detail.
- Otherwise do what the user asks, and use this record only as background.
- The record is history. Do not repeat work that it shows as finished."""


def folder():
    return paths.CACHE / 'cleared-chats'


def path(thread):
    """The brief of a chat that started with /clear, or None."""
    if not isinstance(thread, str) or not CHAT_ID.fullmatch(thread):
        return None
    found = folder() / f'{thread}.json'
    return found if found.is_file() else None


def load(file):
    """The saved record, or {} when there is none or it cannot be read."""
    try:
        record = json.loads(file.read_text(encoding='utf-8')) if file else {}
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) and isinstance(record.get('text'), str) else {}


def cut(text, limit, *, tail=False):
    if len(text) <= limit:
        return text
    return '[…] ' + text[-limit:].lstrip() if tail else text[:limit].rstrip() + ' […]'


def conversation(messages):
    """[(who, text)]: what people, other agents and Claude wrote. Notices, tool calls, watch alerts and commands stay out."""
    rows = []
    for message in messages:
        text = message.get('text')
        if message.get('kind') or not isinstance(text, str) or not text.strip():
            continue
        text = text.strip()
        if message.get('role') == 'assistant':
            rows.append(('Claude', text))
        elif message.get('role') == 'user':
            if message.get('source') == 'tether':
                if message.get('prompt') == 'agent-message':
                    rows.append(('Another agent', text))
            elif not (text.startswith('/') and '\n' not in text and len(text) < 80):
                rows.append(('User', text))
    return rows


def brief(messages, transcript, earlier=None):
    """{'goal', 'transcript', 'text'} for the next chat. earlier: the record this chat itself started with. A chat that
    began with "go" keeps the goal of the chat before it."""
    rows = conversation(messages)
    earlier = earlier or {}
    goal = next((text for who, text in rows if who != 'Claude'), '')
    if len(goal.split()) <= SHORT and earlier.get('goal'):
        goal = earlier['goal']
    goal = cut(goal, GOAL)
    parts = [INTRO, f'Full earlier transcript (JSONL): {transcript}']
    if earlier.get('transcript'):
        parts.append(f"The chat before that one: {earlier['transcript']}")
    if goal:
        parts.append(f'<earlier-goal>\n{goal}\n</earlier-goal>')
    last = next((at for at in range(len(rows) - 1, -1, -1) if rows[at][0] == 'Claude'), None)
    left = TOTAL - sum(map(len, parts))
    recent = []
    for at in range(len(rows) - 1, -1, -1):  # newest first, until the space is used
        who, text = rows[at]
        # The end of a reply says what is done and what comes next. The last one matters most.
        line = f'{who}: {cut(text, LAST_REPLY if at == last else MESSAGE, tail=who == "Claude")}'
        if len(line) > left:
            break
        left -= len(line) + 2
        recent.append(line)
    if recent:
        parts.append('<latest-messages>\n' + '\n\n'.join(reversed(recent)) + '\n</latest-messages>')
    return {'goal': goal, 'transcript': str(transcript), 'text': '\n\n'.join(parts)}


def save(record):
    """Write the brief of a chat that has no id yet. Returns its file."""
    place = folder()
    place.mkdir(parents=True, exist_ok=True, mode=0o700)
    place.chmod(0o700)
    for old in place.iterdir():
        try:
            if old.stat().st_mtime < time.time() - KEEP:
                old.unlink()
        except OSError:
            continue  # another request pruned it
    file = place / f'starting-{uuid4().hex}.json'
    write_private_json(file, record)
    return file


def bind(file, thread):
    """The new chat has an id: keep its brief under that id. The chat's host calls this. Returns the file."""
    if not CHAT_ID.fullmatch(thread):
        raise ValueError('The new chat has no valid id.')
    kept = file.with_name(f'{thread}.json')
    os.replace(file, kept)
    return kept
