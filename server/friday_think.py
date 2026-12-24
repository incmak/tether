"""Friday's temporary Claude thinking chats and their saved turns."""
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

try:
    from . import agents, command_history, friday_drafts as drafts, friday_notes as notes, friday_proxy, paths, terminal_input
except ImportError:
    import agents
    import command_history
    import friday_drafts as drafts
    import friday_notes as notes
    import friday_proxy
    import paths
    import terminal_input

PREFIX = '/mobile/api/friday-think'
FRIDAY_GRANT = f'{PREFIX}/friday-grant'
FRIDAY_TICKET = f'{PREFIX}/friday-ticket'
ACTIONS = ('start', 'say', 'close', 'asked')
CHAT_ID = re.compile(r'T[0-9]+')
APPROVAL_ID = re.compile(r'[0-9a-f]{64}')
OPEN = ('starting', 'ready', 'thinking')
PLANNING_SKILLS = ('/grilling', '/grill-me', '/grill-with-docs', '/wayfinder', '/prototype', '/to-spec', '/to-tickets')
REPLY_WAIT_THINK = 10 * 60
STALE = REPLY_WAIT_THINK + 60
ARCHIVE_AGE = 30 * 86400
ARCHIVE_LIMIT = 20
TITLE_LIMIT = 80
TURN_LIMIT = 200
TEXT_LIMIT = 4000
REPLY_LIMIT = 60000
SHORT_LIMIT = 400
STOPPED = 'Thinking stopped. Say it again.'
GONE = 'The thinking chat changed. Say open a thinking chat to start again.'
CONTEXT_CHANGED = 'The named chat changed. Say it again.'
THINK_CLOSE_QUESTION = 'Should I close the thinking chat?'
UNVERIFIED_CLOSE = 'The pane was left open because its thinking chat could not be verified.'
BUSY = 'Claude is still thinking about the last point.'
NO_REPLY = ('Claude did not answer in 10 minutes. If it shows a question on screen, '
            'Tether does not answer it.')
STORE_ERROR = 'Saved thinking chats could not be read.'
TICKET_REFUSED = 'Friday did not approve this message.'
TICKET_TTL = 120
_tickets = {}
_ticket_outcomes = {}
_ticket_lock = threading.Lock()
# One line: start_agent types the launch command at a shell prompt, and a newline would end the command early.
THINK_RULES = ' '.join("""You are Mak's thinking partner. Mak talks by voice through Friday, a voice assistant; each user turn is Mak's words
as heard by speech-to-text, so expect transcription errors and ask when a word is unclear. Answer like a sharp
colleague: short paragraphs, one question at a time when you interview. Use the planning skills when they fit:
/grilling or /grill-me to stress-test, /grill-with-docs to also record decisions, /wayfinder for work bigger than one
session, /prototype for UI ideas, /to-spec and /to-tickets to finish. The issue tracker is the local markdown tracker:
write specs and tickets as Markdown files under .scratch/ in the current folder, never to GitHub or another online
tracker, and never add backlog items or start other sessions. Do not send messages, emails or posts to anyone. End
every reply with exactly one fenced block tagged tether-speak that holds plain text of at most 40 words for Friday to
read aloud: the gist and the one thing you need from Mak.""".split())
THINK_ARGS = (
    '--model', drafts.OPUS, '--permission-mode', 'auto',
    '--setting-sources', 'user',
    '--settings', '{"disableAllHooks":true,"autoMemoryEnabled":false,"skillOverrides":{"auto-mode-setup":"off"}}',
    '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--no-chrome',
    '--disallowedTools', 'AskUserQuestion,EnterPlanMode,ExitPlanMode',
    '--append-system-prompt', THINK_RULES,
)
SAFE_JOB_ERRORS = frozenset((
    str(terminal_input.DraftUnverified()),
    str(terminal_input.DraftUnverified(too_long=True)),
    str(terminal_input.DraftUnverified(question=True)),
    terminal_input.DeliveryUncertain.ENTER_MESSAGE,
    terminal_input.DeliveryUncertain.HANDOFF_MESSAGE,
    terminal_input.DeliveryUncertain.STARTUP_MESSAGE,
    terminal_input.DeliveryUncertain.QUEUED_MESSAGE,
    'The draft transcript changed.',
    'There is an unsent draft in the agent input. Clear it, then send again.',
    'The message contains terminal control characters.',
))


def _locked(folder):
    return notes._locked(folder, lock_name='.think.lock')


def _text(text, limit):
    return notes._limited(text, limit) and bool(text.strip())


def _valid_turn(turn, number):
    return (isinstance(turn, dict)
            and turn.keys() - {'ticket'} == {'n', 'said', 'skill', 'at', 'reply', 'short', 'short_cut', 'replied_at'}
            and ('ticket' not in turn or (isinstance(turn['ticket'], str) and APPROVAL_ID.fullmatch(turn['ticket'])))
            and type(turn['n']) is int and turn['n'] == number and _text(turn['said'], TEXT_LIMIT)
            and (turn['skill'] is None or turn['skill'] in PLANNING_SKILLS)
            and notes._valid_time(turn['at']) and type(turn['short_cut']) is bool
            and (turn['short'] is None or notes._limited(turn['short'], SHORT_LIMIT))
            and (turn['reply'] is None or notes._limited(turn['reply'], REPLY_LIMIT))
            and (turn['replied_at'] is None or notes._valid_time(turn['replied_at'])))


def _valid(record):
    fields = {'id', 'title', 'state', 'error', 'folder', 'context', 'started', 'updated', 'closed_at',
              'chat', 'asked_close', 'turns'}
    if not isinstance(record, dict) or record.keys() - {'close_question'} != fields:
        return False
    if 'close_question' in record:
        question = record['close_question']
        if (not isinstance(question, dict) or question.keys() - {'call_started'} != {'at', 'pane', 'thread'}
                or ('call_started' in question and not notes._valid_time(question['call_started']))
                or ('call_started' not in question and record['asked_close'] is not True)
                or not notes._valid_time(question['at']) or not isinstance(question['pane'], str)
                or not notes.PANE.fullmatch(question['pane']) or not isinstance(question['thread'], str)):
            return False
    chat, turns, closed_at = record['chat'], record['turns'], record['closed_at']
    return (isinstance(record['id'], str) and CHAT_ID.fullmatch(record['id'])
            and _text(record['title'], TITLE_LIMIT) and record['state'] in (*OPEN, 'failed', 'closed')
            and (record['error'] is None or notes._limited(record['error'], 300))
            and isinstance(record['folder'], str) and (record['context'] is None or isinstance(record['context'], str))
            and notes._valid_time(record['started']) and notes._valid_time(record['updated'])
            and (notes._valid_time(closed_at) if record['state'] == 'closed' else closed_at is None)
            and (chat is None or (notes._fields(chat, 'pane', 'thread', 'name', 'stamp') and notes._valid_chat(chat)))
            and type(record['asked_close']) is bool and isinstance(turns, list) and len(turns) <= TURN_LIMIT
            and all(_valid_turn(turn, n) for n, turn in enumerate(turns, 1)))


def _load(folder, now, *, strict=False):
    try:
        source = (folder / 'think.json').read_bytes().decode('utf-8')
        data = json.loads(source)
        if (not isinstance(data, dict) or type(data.get('version')) is not int or data['version'] != 1
                or not isinstance(data.get('chats'), list)):
            raise ValueError('Invalid thinking store.')
    except FileNotFoundError:
        data = {'chats': []}
    except (ValueError, RecursionError) as exc:
        if strict:
            raise notes.NotesError(STORE_ERROR, 503) from exc
        data = {'chats': []}
    saved_next = data.get('next')
    next_id = max(1, saved_next) if type(saved_next) is int else 1
    chats, order, seen = [], [], set()
    raw = None
    for index, chat in enumerate(data['chats']):
        ident = chat.get('id') if isinstance(chat, dict) else None
        if isinstance(ident, str) and CHAT_ID.fullmatch(ident):
            try:
                next_id = max(next_id, int(ident[1:]) + 1)
            except ValueError:
                pass
        if not _valid(chat) or ident in seen:
            if raw is None:
                raw = list(notes._raw_records(source, 'chats'))
            order.append(raw[index])
            continue
        seen.add(ident)
        if chat['state'] in ('starting', 'thinking') and now - chat['updated'] > STALE:
            chat.update(state='failed', error=STOPPED)
        chats.append(chat)
        order.append(chat)
    return {'next': next_id, 'chats': chats, 'order': order}


def _save(folder, data):
    notes._save_records(folder, data, 'think', 'chats')


def _archive(chats, now):
    closed = sorted((chat for chat in chats if chat['state'] == 'closed'), key=lambda chat: chat['closed_at'])
    keep = {id(chat) for chat in closed[-ARCHIVE_LIMIT:] if now - chat['closed_at'] <= ARCHIVE_AGE}
    return [chat for chat in chats if chat['state'] != 'closed' or id(chat) in keep]


def _find(chats, chat_id):
    return next((chat for chat in chats if chat['id'] == chat_id), None)


def _open(chats):
    return next((chat for chat in chats if chat['state'] in OPEN), None)


def public(chat):
    identity = chat['chat']
    result = {key: value for key, value in chat.items() if key != 'close_question'}
    result['turns'] = [{key: value for key, value in turn.items() if key != 'ticket'} for turn in chat['turns']]
    return dict(result, chat={key: value for key, value in identity.items() if key != 'stamp'} if identity else None)


def listing(now=None, *, strict=False):
    now = time.time() if now is None else now
    chats = _archive(_load(paths.friday_notes(), now, strict=strict)['chats'], now)
    opened = _open(chats)
    return {'chats': [public(chat) for chat in sorted(reversed(chats), key=lambda chat: -chat['started'])],
            'open': opened['id'] if opened else None}


def latest(now=None, *, chat_id=None, include_last=False):
    """A small result for the voice worker, with no transcript or pane stamp."""
    now = time.time() if now is None else now
    data = _load(paths.friday_notes(), now, strict=True)
    chat = _find(data['chats'], chat_id) if chat_id else _open(data['chats'])
    if chat is None and include_last and not chat_id:
        chat = max(reversed(_archive(data['chats'], now)), key=lambda entry: entry['started'], default=None)
    if chat is None:
        return None
    identity = chat['chat'] or {}
    turn = chat['turns'][-1] if chat['turns'] else {}
    return dict(id=chat['id'], title=chat['title'], state=chat['state'], pane=identity.get('pane'),
                thread=identity.get('thread'), n=turn.get('n'), short=turn.get('short'),
                length=len(turn.get('reply') or ''))


def read_reply(chat_id, which, now=None):
    data = _load(paths.friday_notes(), time.time() if now is None else now, strict=True)
    chat = _find(data['chats'], chat_id)
    if chat is None or chat['state'] not in OPEN:
        raise notes.NotesError(GONE, 409)
    for turn in reversed(chat['turns']):
        if turn['reply'] is not None:
            return {'id': chat_id, 'n': turn['n'], 'text': turn['reply' if which == 'all' else 'short']}
    raise notes.NotesError('Claude has not answered yet.', 409)


def _turn(number, text, skill, now):
    return dict(n=number, said=text, skill=skill, at=now, reply=None, short=None, short_cut=False, replied_at=None)


def skill_installed(skill):
    return skill in PLANNING_SKILLS and (paths.HOME / '.claude' / 'skills' / skill[1:] / 'SKILL.md').is_file()


def _check_text(text, skill):
    if not _text(text, TEXT_LIMIT):
        raise notes.NotesError('Use 1 to 4000 characters of text.')
    drafts._check_prefix(text, error='The words start with a command character.')
    if any(ord(char) < 32 and char not in '\n\t' or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in text):
        raise notes.NotesError('Use plain text for your words.')
    if skill is not None and not skill_installed(skill):
        raise notes.NotesError('Choose an installed planning skill.')


def _start_title(title):
    title = notes._title(title)
    if not _text(title, TITLE_LIMIT):
        raise notes.NotesError('Use a topic name of 1 to 80 characters.')
    return title


def _bound_chat(folder, now, chat_id, pane, thread):
    data = _load(folder, now, strict=True)
    chat = _find(data['chats'], chat_id)
    identity = chat and chat['chat']
    if not identity or (pane, thread) != (identity['pane'], identity['thread']) or chat['state'] not in OPEN:
        raise notes.NotesError(GONE, 409)
    return data, chat


def _entry(identity, runtime):
    entry = drafts._bound(runtime.entries(), identity['pane'], identity['thread'], GONE, agent='claude')
    if not entry.get('friday_think') or drafts._stamp(identity['pane'], runtime.run, GONE) != identity['stamp']:
        raise notes.NotesError(GONE, 409)
    return entry


def _job_state(folder, expected, runtime):
    data = _load(folder, runtime.clock(), strict=True)
    current = _find(data['chats'], expected['id'])
    if current and all(current[key] == expected[key] for key in ('state', 'updated', 'chat', 'turns')):
        return data, current
    return data, None


def _change(folder, expected, runtime, **changes):
    with _locked(folder):
        data, current = _job_state(folder, expected, runtime)
        if current is None:
            return False
        current.update(changes)
        _save(folder, data)
        expected.update(changes)
        return True


FENCE = re.compile(r'^[ \t]*(`{3,}|~{3,})(.*)$')


def _short(reply):
    prose, voice = [], ''
    fence = ''
    speak_block = False
    block = []
    for line in reply.splitlines():
        if fence:
            end = line.strip()
            if len(end) >= len(fence) and not end.strip(fence[0]):
                if speak_block:
                    voice = ' '.join(' '.join(block).split()) or voice
                fence = ''
            elif speak_block:
                block.append(line)
        elif match := FENCE.fullmatch(line):
            fence, tag = match.groups()
            speak_block = tag.strip() == 'tether-speak'
            block = []
        else:
            prose.append(line)
    if voice:
        return voice[:SHORT_LIMIT], len(voice) > SHORT_LIMIT
    words = []
    for sentence in re.split(r'(?<=[.!?])\s+', ' '.join(prose)):
        part = sentence.split()
        if len(words) + len(part) > 40:
            if not words:
                words = part[:40]
            break
        words.extend(part)
    return ' '.join(words)[:SHORT_LIMIT], True


def _end(chat, runtime):
    identity = chat['chat']
    if identity is None:
        return False

    def matches():
        if drafts._stamp(identity['pane'], runtime.run, GONE) != identity['stamp']:
            return False
        if identity['thread']:
            entry = drafts._bound(runtime.entries(), identity['pane'], identity['thread'], GONE, agent='claude')
            return entry.get('friday_think', False)
        entry = next((item for item in runtime.entries() if item['id'] == identity['pane']), None)
        return bool(entry and entry.get('friday_think') and entry['agent'] in ('shell', 'claude'))

    def still_ours():
        try:
            return matches()
        except notes.NotesError:
            return False
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            if identity['thread']:
                return False
            raise

    return drafts._end(identity, runtime, stamp_only=True, matches=still_ours)


def _job(folder, expected, runtime, *, profile=None, context=None):
    launching = profile is not None
    failure = 'The thinking chat did not start.' if launching else 'The words did not reach the thinking chat.'
    turn = expected['turns'][-1]
    message = f"{turn['skill']} {turn['said']}" if turn['skill'] else turn['said']
    if context:
        message += '\n\n' + context
    try:
        identity = expected['chat']
        if identity is None:
            return
        if launching:
            identity = drafts._launch(
                identity, expected['folder'], runtime, profile=profile, store_lock=lambda: _locked(folder),
                still_wanted=lambda: _job_state(folder, expected, runtime)[1] is not None,
                save_thread=lambda thread: _change(folder, expected, runtime, chat=dict(identity, thread=thread),
                                                   updated=runtime.clock()))
            if identity is None:
                return
        with _locked(folder), runtime.lock:
            data, current = _job_state(folder, expected, runtime)
            if current is None:
                return
            entry = _entry(identity, runtime)
            if not entry.get('writable') or runtime.status(entry)['state'] != 'Idle':
                raise notes.NotesError(BUSY, 409)
            read_reply = runtime.reply_reader(entry, message)
            now = runtime.clock()
            current.update(state='thinking', updated=now)
            _save(folder, data)
            expected.update(state='thinking', updated=now)
            failure = 'The words did not reach the thinking chat.'
            runtime.send(entry, message)
        launching = False
        failure = 'Claude’s reply could not be read.'
        next_check = runtime.monotonic() + 5

        def read():
            nonlocal next_check
            reply = read_reply()
            reply = reply if reply and reply.strip() else None
            now = runtime.monotonic()
            # Read the transcript often. Process discovery is more expensive
            # and only needs to detect a lost pane while the reply is pending.
            if reply is not None or now >= next_check:
                _entry(identity, runtime)
                next_check = now + 5
            return reply

        reply = drafts._poll(runtime, runtime.monotonic() + REPLY_WAIT_THINK, read)
        now = runtime.clock()
        if reply is None:
            _entry(identity, runtime)
            _change(folder, expected, runtime, state='ready', error=NO_REPLY, updated=now)
        else:
            short, cut = _short(reply)
            saved_turn = dict(turn, reply=reply[:REPLY_LIMIT], short=short, short_cut=cut, replied_at=now)
            _change(folder, expected, runtime, state='ready', error=None, updated=now,
                    turns=expected['turns'][:-1] + [saved_turn])
    except Exception as exc:
        gone = (isinstance(exc, notes.NotesError) and str(exc) == GONE
                or isinstance(exc, terminal_input.ConversationChanged))
        error = GONE if gone else str(exc) if isinstance(exc, notes.NotesError) else failure
        if not gone and not isinstance(exc, notes.NotesError):
            # Exception text can contain a command, prompt, or path. Only log known messages.
            detail = str(exc)
            if detail not in SAFE_JOB_ERRORS:
                if isinstance(exc, OSError) and exc.errno:
                    detail = os.strerror(exc.errno)
                elif isinstance(exc, subprocess.CalledProcessError):
                    detail = f'Command exited with status {exc.returncode}.'
                elif isinstance(exc, subprocess.TimeoutExpired):
                    detail = 'Command timed out.'
                else:
                    detail = f'{failure} Exception message omitted.'
            print(f'Friday thinking: {type(exc).__name__}: {detail}', file=sys.stderr)
        _fail(folder, expected, runtime, error, failed=launching or gone, cleanup=launching)


def _fail(folder, expected, runtime, error, *, failed, cleanup=False):
    try:
        with _locked(folder):
            data, current = _job_state(folder, expected, runtime)
            if current is None:
                return
            if cleanup:
                try:
                    _end(current, runtime)
                except notes.NotesError as exc:
                    print(f'Friday thinking cleanup: {exc}', file=sys.stderr)
            current.update(state='failed' if failed else 'ready', error=error[:300], updated=runtime.clock())
            _save(folder, data)
    except (notes.NotesError, OSError) as exc:
        print(f'Friday thinking store: {type(exc).__name__}', file=sys.stderr)


def _spawn(folder, expected, runtime, *, profile=None, context=None):
    try:
        runtime.spawn(lambda: _job(folder, expected, runtime, profile=profile, context=context))
    except RuntimeError:
        _fail(folder, expected, runtime, 'The thinking job could not start.',
              failed=profile is not None, cleanup=profile is not None)


def start(title, first, chat=None, skill=None, now=None, *, runtime, chat_pane=None, chat_thread=None):
    title = _start_title(title)
    _check_text(first, skill)
    now, folder = drafts._clock(now, runtime), paths.friday_notes()
    with _locked(folder):
        data = _load(folder, now, strict=True)
        if opened := _open(data['chats']):
            raise notes.NotesError(f"A thinking chat about {opened['title']} is open. Say pick it up, or close it first.", 409)
        name = drafts._pane_name('Think', title)
        profile = drafts.LaunchProfile(THINK_ARGS, agents.FRIDAY_THINK_ROLE, name)
        identity = context_title = context = None

        def remember_pane(pane):
            nonlocal identity
            identity = dict(pane=pane, name=name, thread='', stamp=drafts._stamp(pane, runtime.run, GONE))

        root = paths.friday_think().resolve()
        while (root / f"T{data['next']}").exists() or (root / f"T{data['next']}").is_symlink():
            data['next'] += 1
        ident = f"T{data['next']}"
        scratch = root / ident
        if not drafts._claude_trusts(scratch):
            raise notes.NotesError(drafts._trust_error(scratch))
        try:
            with runtime.lock:
                if chat is not None:
                    target = drafts.resolve(chat, runtime=runtime)
                    if (target['pane'], target['thread']) != (chat_pane, chat_thread):
                        raise notes.NotesError(CONTEXT_CHANGED, 409)
                    entry = drafts._bound(runtime.entries(), chat_pane, chat_thread, CONTEXT_CHANGED)
                    cwd = runtime.folder(entry)
                    if not cwd:
                        raise notes.NotesError('The named chat has no current folder.', 409)
                    context_title = target['name']
                    context = (f"Context: Mak's chat {notes._title(context_title)} works in {cwd}. "
                               'You may read files there; do not edit them.')
                launch_folder = drafts._launch_folder(None, None, scratch=scratch)
                drafts._make_pane(launch_folder, runtime.entries(), runtime.run, remember_pane, profile=profile, now=now)
                runtime.invalidate()
            expected = dict(id=ident, title=title, state='starting', error=None, folder=launch_folder,
                            context=context_title, started=now, updated=now, closed_at=None, chat=identity,
                            asked_close=False, turns=[_turn(1, first, skill, now)])
            data['next'] += 1
            data['chats'].append(expected)
            _save(folder, data)
        except Exception as exc:
            if identity is not None:
                try:
                    drafts._end(identity, runtime, stamp_only=True)
                except notes.NotesError as cleanup_error:
                    print(f'Friday thinking cleanup: {cleanup_error}', file=sys.stderr)
            if isinstance(exc, notes.NotesError):
                raise
            raise notes.NotesError('The thinking chat did not start.', 503) from exc
    _spawn(folder, expected, runtime, profile=profile, context=context)
    return {'id': ident, 'state': 'starting', 'chat': name}


def say(chat_id, pane, thread, text, skill=None, now=None, *, runtime, ticket=None):
    _check_text(text, skill)
    now, folder = drafts._clock(now, runtime), paths.friday_notes()
    with _locked(folder), runtime.lock:
        data, chat = _bound_chat(folder, now, chat_id, pane, thread)
        identity = chat['chat']
        try:
            _entry(identity, runtime)
        except notes.NotesError:
            if chat['state'] != 'starting' or identity['thread']:
                chat.update(state='failed', error=GONE, updated=now)
                _save(folder, data)
            raise
        if chat['state'] != 'ready':
            raise notes.NotesError(BUSY, 409)
        turns = chat['turns']
        if len(turns) >= TURN_LIMIT:
            raise notes.NotesError('This thinking chat already has 200 turns.', 409)
        number = len(turns) + 1
        turn = _turn(number, text, skill, now)
        if ticket is not None:
            turn['ticket'] = _ticket_digest(ticket)
        chat.update(state='thinking', updated=now, error=None, turns=turns + [turn])
        _save(folder, data)
    _spawn(folder, chat, runtime)
    return {'id': chat_id, 'n': number, 'state': 'thinking'}


def _close(chat, now, runtime):
    if not _end(chat, runtime) and chat['chat'] and chat['chat']['thread']:
        chat['error'] = UNVERIFIED_CLOSE
    chat.update(state='closed', updated=now, closed_at=now)


def close(chat_id, pane, thread, now=None, *, runtime):
    now, folder = drafts._clock(now, runtime), paths.friday_notes()
    with _locked(folder):
        data = _load(folder, now, strict=True)
        chat = _find(data['chats'], chat_id)
        identity = chat and chat['chat']
        opened = _open(data['chats'])
        # An empty pair can only cancel a starting record with no pane attached.
        expected = ((identity['pane'], identity['thread']) if identity else
                    ('', '') if chat and chat['state'] == 'starting' else None)
        if opened is not None and opened is not chat:
            raise notes.NotesError(GONE, 409)
        if (pane, thread) != expected:
            # The launcher can save the thread after Friday resolves the starting pane.
            if not identity or opened is not chat or pane != identity['pane'] or thread != '':
                raise notes.NotesError(GONE, 409)
            with runtime.lock:
                entry = next((item for item in runtime.entries() if item['id'] == pane), None)
                if (not entry or not entry.get('friday_think')
                        or drafts._stamp(pane, runtime.run, GONE) != identity['stamp']):
                    raise notes.NotesError(GONE, 409)
        if chat['state'] != 'closed':
            _close(chat, now, runtime)
            data['chats'] = _archive(data['chats'], now)
            _save(folder, data)
    return {'state': 'closed'}


def mark_asked(chat_id, call_started, now=None):
    now, folder = time.time() if now is None else now, paths.friday_notes()
    if call_started is None:
        return {'ask_close': False}
    with _locked(folder):
        data = _load(folder, now, strict=True)
        chat = _find(data['chats'], chat_id)
        if (not chat or chat['state'] not in OPEN or chat['asked_close'] or not chat['chat']
                or chat.get('close_question', {}).get('call_started', float('-inf')) >= call_started):
            return {'ask_close': False}
        identity = chat['chat']
        chat['close_question'] = dict(at=now, call_started=call_started, pane=identity['pane'], thread=identity['thread'])
        _save(folder, data)
    return {'ask_close': True}


def last_sentence(text):
    return re.split(r'(?<=[.!?])\s+(?=\S)', text.lstrip())[-1]


def is_close_question(text):
    return last_sentence(text).rstrip() == THINK_CLOSE_QUESTION


def close_question_target(text, call_started, now=None):
    """Find the identity recorded by /asked before the browser sent its speech."""
    now = time.time() if now is None else now
    data = _load(paths.friday_notes(), now, strict=True)
    matches = []
    for chat in data['chats']:
        question = chat.get('close_question')
        if (question is not None and question.get('call_started') == call_started
                and text == f"Your thinking chat about {chat['title']} is still open. {THINK_CLOSE_QUESTION}"):
            matches.append((chat['id'], question['pane'], question['thread']))
    # The say event carries text only. Two questions with identical text in one call are ambiguous.
    return matches[0] if len(matches) == 1 else None


def deliver_close_question(call_started, target, *, own_question=False, now=None):
    """Record the spoken question and return the identity its answer may close."""
    if target is None:
        return None
    now, folder = time.time() if now is None else now, paths.friday_notes()
    with _locked(folder):
        data = _load(folder, now, strict=True)
        chat = _open(data['chats'])
        if not chat or not chat['chat'] or (chat['id'], chat['chat']['pane'], chat['chat']['thread']) != target:
            return None
        if not own_question:
            question = chat.get('close_question', {})
            if (question.get('call_started'), question.get('pane'), question.get('thread')) != (call_started, *target[1:]):
                return None
        if not chat['asked_close']:
            chat['asked_close'] = True
            _save(folder, data)
        return target


def sweep(now=None, *, runtime):
    now, folder = drafts._clock(now, runtime), paths.friday_notes()
    with _locked(folder):
        data = _load(folder, now, strict=True)
        changed = False
        for chat in data['chats']:
            if chat['state'] == 'closed' or now - chat['updated'] <= drafts.CLOSE_AGE:
                continue
            try:
                _close(chat, now, runtime)
                changed = True
            except notes.NotesError as exc:
                print(f"Friday thinking {chat['id']}: {exc}", file=sys.stderr)
        archived = _archive(data['chats'], now)
        if changed or len(archived) != len(data['chats']):
            data['chats'] = archived
            _save(folder, data)


_sweep_lock = threading.Lock()
_last_sweep = float('-inf')


def schedule_sweep(*, runtime):
    global _last_sweep
    with _sweep_lock:
        now = runtime.monotonic()
        if now - _last_sweep < drafts.SWEEP_INTERVAL:
            return
        _last_sweep = now

    def job():
        try:
            sweep(runtime=runtime)
        except Exception:
            logging.exception('Friday thinking sweep failed')

    runtime.spawn(job)


def handles(path):
    path = path.partition('?')[0]
    return path == PREFIX or path in (f'{PREFIX}/{action}' for action in ACTIONS)


def get(handler, *, runtime):
    try:
        if urlsplit(handler.path).path != PREFIX:
            raise notes.NotesError('Not found', 404)
        schedule_sweep(runtime=runtime)
        handler.respond(200, listing(runtime.clock(), strict=True))
    except notes.NotesError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except OSError:
        handler.respond(503, {'error': STORE_ERROR})


def _identifier(value):
    if not isinstance(value, str) or not CHAT_ID.fullmatch(value):
        raise notes.NotesError('Use a thinking chat id.')
    return value


def _check_pane_thread(pane, thread, *, closing=False):
    if closing and (pane, thread) == ('', ''):
        return
    if (not isinstance(pane, str) or not notes.PANE.fullmatch(pane)
            or not isinstance(thread, str) or not (thread.strip() or closing and thread == '')):
        raise notes.NotesError('Use a pane and conversation id.')


def _ticket_fields(action, body):
    if action == 'start':
        # The tool names the field topic. The store and page call it title.
        return (body.get('title', body.get('topic')), body.get('first'), body.get('chat'), body.get('skill'),
                body.get('chat_pane'), body.get('chat_thread'))
    return body.get('id'), body.get('pane'), body.get('thread'), body.get('text'), body.get('skill')


def _check_start_context(body, chat, pane, thread):
    if chat is not None:
        if not _text(chat, TEXT_LIMIT):
            raise notes.NotesError('Use a chat name.')
        _check_pane_thread(pane, thread)
    elif 'chat_pane' in body or 'chat_thread' in body:
        raise notes.NotesError('Use a chat name.')


def _prune_tickets(now):
    for ticket in [key for key, entry in _tickets.items() if entry[2] <= now]:
        del _tickets[ticket]


def _ticket_digest(ticket):
    return hashlib.sha256(ticket.encode()).hexdigest()


def _mint_ticket(action, fields, runtime):
    with _ticket_lock:
        if action == 'say':
            # Both mint and resolve take the ticket lock before the store lock.
            chat_id, pane, thread, _, _ = fields
            folder = paths.friday_notes()
            with _locked(folder):
                _bound_chat(folder, runtime.clock(), chat_id, pane, thread)
        # Monotonic: a wall-clock step back must not extend a ticket.
        now = runtime.monotonic()
        _prune_tickets(now)
        ticket = secrets.token_urlsafe(32)
        _tickets[ticket] = action, fields, now + TICKET_TTL
    return ticket


def _consume_ticket(ticket, action, fields, runtime):
    with _ticket_lock:
        now = runtime.monotonic()
        _prune_tickets(now)
        entry = _tickets.pop(ticket, None) if isinstance(ticket, str) else None
        if entry is None or entry[:2] != (action, fields):
            raise notes.NotesError(TICKET_REFUSED, 403)
        if action == 'say':
            # Processing can outlast the TTL for unused tickets.
            _ticket_outcomes[ticket] = 'pending'


def _resolve_ticket(ticket, chat_id, runtime):
    with _ticket_lock:
        _prune_tickets(runtime.monotonic())
        if _tickets.pop(ticket, None) is not None:
            return {'outcome': 'revoked'}
        if ticket in _ticket_outcomes:
            return {'outcome': 'pending'}
        folder = paths.friday_notes()
        with _locked(folder):
            chat = _find(_load(folder, runtime.clock(), strict=True)['chats'], chat_id)
            digest = _ticket_digest(ticket)
            if chat:
                for turn in chat['turns']:
                    if turn.get('ticket') == digest:
                        return {'outcome': 'accepted', 'n': turn['n']}
        return {'outcome': 'revoked'}


def friday_ticket(handler, *, runtime_factory):
    try:
        if not command_history.friday_authorized(handler):
            handler.respond(403, {'error': 'Friday access refused.'})
            return
        size = int(handler.headers.get('Content-Length', '0'))
        # JSON escaping can use twelve bytes per character in both first and chat.
        if not 0 < size <= 128 * 1024:
            raise notes.NotesError('Message is too large.', 413)
        raw = handler.rfile.read(size)
        if len(raw) != size:
            raise ValueError('Incomplete request.')
        body = json.loads(raw)
        if not isinstance(body, dict) or (action := body.get('action')) not in ('start', 'say', 'resolve'):
            raise ValueError('Use a start, say or resolve action.')
        runtime = runtime_factory()
        if action == 'resolve':
            ticket = body.get('ticket')
            if not isinstance(ticket, str) or not ticket or not ticket.isascii():
                raise ValueError('Use a ticket.')
            ident = _identifier(body.get('id'))
            handler.respond(200, _resolve_ticket(ticket, ident, runtime))
            return
        fields = _ticket_fields(action, body)
        if action == 'start':
            title, first, chat, skill, chat_pane, chat_thread = fields
            _start_title(title)
            _check_text(first, skill)
            _check_start_context(body, chat, chat_pane, chat_thread)
        else:
            ident, pane, thread, text, skill = fields
            _identifier(ident)
            _check_pane_thread(pane, thread)
            _check_text(text, skill)
        ticket = _mint_ticket(action, fields, runtime)
        handler.respond(200, {'ticket': ticket})
    except notes.NotesError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (ValueError, RecursionError):
        handler.respond(400, {'error': 'Invalid ticket request.'})
    except OSError:
        handler.respond(503, {'error': 'The thinking chat could not be checked.'})


def friday_grant(handler, *, runtime_factory):
    try:
        if not command_history.friday_authorized(handler):
            handler.respond(403, {'error': 'Friday access refused.'})
            return
        query = parse_qs(urlsplit(handler.path).query)
        ident = _identifier(query.get('id', [None])[0])
        approval = query.get('approval', [None])[0]
        if approval is not None and not APPROVAL_ID.fullmatch(approval):
            raise notes.NotesError('Use an approval id.')
        runtime = runtime_factory()
        folder = paths.friday_notes()
        with _locked(folder), runtime.lock:
            chat = _find(_load(folder, runtime.clock(), strict=True)['chats'], ident)
            identity = chat and chat['chat']
            entry = None
            if identity and chat['state'] in OPEN and identity['thread']:
                try:
                    entry = _entry(identity, runtime)
                except notes.NotesError:
                    pass
            result = dict(id=ident, state=chat['state'] if chat else 'closed',
                          pane=identity['pane'] if identity else None,
                          thread=identity['thread'] if identity else None, role_ok=entry is not None)
            if approval is not None:
                # Existing Live events name the chat but identify the request by
                # fingerprint. Compare it on the verified pane without acting on it.
                pending = runtime.status(entry).get('approval') if entry is not None else None
                result['approval_ok'] = bool(pending and pending.get('id') == approval)
        handler.respond(200, result)
    except notes.NotesError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (OSError, subprocess.SubprocessError):
        handler.respond(503, {'error': 'The thinking chat could not be checked.'})


def serve(handler, body, *, runtime):
    action = handler.path.partition('?')[0][len(PREFIX) + 1:]
    try:
        if not isinstance(body, dict):
            raise notes.NotesError('Use a JSON object.')
        if action in ('start', 'say'):
            fields = _ticket_fields(action, body)
            ticket = body.get('ticket')
            _consume_ticket(ticket, action, fields, runtime)
            if action == 'start':
                title, first, chat, skill, chat_pane, chat_thread = fields
                _check_start_context(body, chat, chat_pane, chat_thread)
                result = start(title, first, chat, skill, runtime=runtime, chat_pane=chat_pane, chat_thread=chat_thread)
            else:
                try:
                    result = say(*fields, runtime=runtime, ticket=ticket)
                finally:
                    with _ticket_lock:
                        del _ticket_outcomes[ticket]
        elif action in ('close', 'asked'):
            ident = _identifier(body.get('id'))
            if action == 'asked':
                result = mark_asked(ident, friday_proxy.call_started(), runtime.clock())
            else:
                pane, thread = body.get('pane'), body.get('thread')
                _check_pane_thread(pane, thread, closing=True)
                result = close(ident, pane, thread, runtime=runtime)
        else:
            raise notes.NotesError('Not found', 404)
        handler.respond(200, result)
    except notes.NotesError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (OSError, subprocess.SubprocessError):
        handler.respond(503, {'error': 'The thinking chat could not be changed.'})
