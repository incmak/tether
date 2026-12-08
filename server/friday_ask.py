"""Friday's one read-only Claude helper, with a fresh conversation per call."""
import json
import logging
import re
import unicodedata
from urllib.parse import parse_qs, urlsplit

import agents
import command_history
import friday_ask_read
import friday_calls
import friday_drafts as drafts
import friday_notes as notes
import friday_think
import helper_tabs
import paths
import terminal_input

PREFIX = '/mobile/api/friday-ask'
ASK_PATH = f'{PREFIX}/ask'
STATUS_PATH = f'{PREFIX}/status'
QUESTION_ID = re.compile(r'A[1-9][0-9]{0,17}')
CALL_ID = re.compile(r'[0-9a-fA-F]{1,128}')
NAME = 'Friday Ask'
RESERVED = drafts.ASK_TARGET
TEXT_LIMIT = 1000
REPLY_WAIT = 180
CLEAR_WAIT = 15
# The first question of a call can wait for a launch or a /clear before its reply.
STALE = drafts.START_WAIT + CLEAR_WAIT + REPLY_WAIT + 60
STORE_ERROR = 'Saved Claude questions could not be read.'
PLAIN_QUESTION = 'I can only ask Claude a plain question.'
PENDING = 'Claude is still looking at the last question.'
BUSY = 'Claude is busy. Try again in a moment.'
GONE = 'The Friday Ask chat changed. Ask again.'
STOPPED = 'Claude stopped looking at the question. Ask again.'
CLEAR_FAILED = 'Claude could not start a fresh chat for this call.'
NO_REPLY = 'Claude did not answer in 3 minutes.'

# Keep the prompt on one line for the verified shell launch.
ASK_RULES = (
    "Answer Mak’s questions about the Tether environment: tabs, reviews, deploys, backlog, files and logs. "
    "Friday, a voice assistant, relays speech-to-text, so expect transcription errors. "
    "You can only read. Never try to change anything. If asked to make a change, say Friday must do it. "
    "Use Read, Grep or Glob for files. For Bash, start every command with "
    + friday_ask_read.LAUNCH + " followed by one of the following. The Tether CLI names are listed by "
    "tether tools. Replace * in git -C with the repository folder. "
    + '; '.join(' '.join(prefix) for prefix in friday_ask_read.PREFIXES) + '. '
    "Keep answers short. End every reply with exactly one fenced block tagged tether-speak containing plain "
    "text of at most 40 words for Friday to read aloud."
)
# Spoken answers leave the machine (Friday's voice model). These rules keep Read, Grep and Glob off the usual
# credential files. They do not cover what read commands can print, such as ps, capture-pane or git show.
# Deny rules win over the Read(~/**) allow rule; Claude Code applies Read rules to Grep and Glob too.
SECRET_DENY = tuple(f'Read({path})' for path in (
    '~/.ssh/**', '~/.gnupg/**', '~/.aws/**', '~/.config/gcloud/**', '~/.config/gh/**', '~/.netrc',
    '~/.git-credentials', '~/.claude/.credentials.json', '~/.codex/auth.json', '~/.docker/config.json',
    '~/**/.env', '~/**/.env.*', f'/{paths.CONFIG.resolve()}/**'))
ASK_ARGS = (
    '--model', drafts.OPUS, '--effort', 'medium',
    '--permission-mode', 'dontAsk', '--setting-sources', '',
    '--settings', '{"disableAllHooks":true,"autoMemoryEnabled":false,"skillOverrides":{"auto-mode-setup":"off"}}',
    '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--no-chrome',
    '--tools', 'Read,Grep,Glob,Bash',
    '--disallowedTools', 'AskUserQuestion,EnterPlanMode,ExitPlanMode', *SECRET_DENY,
    '--append-system-prompt', ASK_RULES,
    '--allowedTools', 'Read(~/**)', f'Bash({friday_ask_read.LAUNCH}:*)',
)
PROFILE = drafts.LaunchProfile(ASK_ARGS, agents.FRIDAY_ASK_ROLE, NAME)


def _locked(folder):
    return notes._locked(folder, lock_name='.ask.lock')


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _question(text):
    if not isinstance(text, str) or any(unicodedata.category(char) in ('Cc', 'Cf', 'Cs') for char in text):
        raise notes.NotesError(PLAIN_QUESTION)
    text = text.strip()
    if not 1 <= len(text) <= TEXT_LIMIT:
        raise notes.NotesError(PLAIN_QUESTION)
    drafts._check_prefix(text, error=PLAIN_QUESTION, extra=('&',))
    return text


def _valid_helper(helper):
    if not notes._fields(helper, 'pane', 'stamp', 'thread', 'pid', 'proc_start', 'call', 'used'):
        return False
    stamp = helper['stamp']
    return (_matches(notes.PANE, helper['pane']) and isinstance(stamp, list) and len(stamp) == 4
            and all(isinstance(field, str) for field in stamp) and stamp[1] == helper['pane'] and stamp[3].isdigit()
            and _matches(CALL_ID, helper['call']) and type(helper['used']) is bool
            and ((helper['thread'] is None and helper['pid'] is None and helper['proc_start'] is None
                  and not helper['used']) or (_matches(terminal_input.UUID, helper['thread'])
                  and type(helper['pid']) is int and helper['pid'] > 0
                  and notes._limited(helper['proc_start'], 256) and bool(helper['proc_start']))))


def _valid(record):
    if not notes._fields(record, 'id', 'call', 'question', 'state', 'reply', 'short', 'error', 'asked_at', 'replied_at'):
        return False
    if (not _matches(QUESTION_ID, record['id']) or not _matches(CALL_ID, record['call'])
            or not notes._valid_time(record['asked_at'])):
        return False
    try:
        if _question(record['question']) != record['question']:
            return False
    except notes.NotesError:
        return False
    state, reply, short, error, replied = (record[key] for key in ('state', 'reply', 'short', 'error', 'replied_at'))
    if state == 'asking':
        return reply is short is error is replied is None
    if state == 'answered':
        return (notes._limited(reply, friday_think.REPLY_LIMIT) and notes._limited(short, friday_think.SHORT_LIMIT)
                and bool(short) and len(short.split()) <= 40 and error is None and notes._valid_time(replied))
    return (state == 'failed' and reply is short is None and notes._limited(error, notes.DRAFT_ERROR_LIMIT)
            and bool(error) and notes._valid_time(replied))


def _load(folder, now):
    try:
        data = json.loads((folder / 'ask.json').read_bytes(), object_pairs_hook=drafts._unique_object)
        if (not notes._fields(data, 'version', 'next', 'helper', 'questions')
                or type(data['version']) is not int or data['version'] != 1
                or type(data['next']) is not int or not 1 <= data['next'] < 10**18
                or (data['helper'] is not None and not _valid_helper(data['helper']))
                or not isinstance(data['questions'], list) or len(data['questions']) > 20
                or not all(_valid(record) for record in data['questions'])):
            raise ValueError
        ids = [int(record['id'][1:]) for record in data['questions']]
        if ids != sorted(set(ids)) or any(ident >= data['next'] for ident in ids):
            raise ValueError
        for record in data['questions']:
            if record['state'] == 'asking' and now - record['asked_at'] > STALE:
                record.update(state='failed', error=STOPPED, replied_at=now)
        return data
    except FileNotFoundError:
        return dict(version=1, next=1, helper=None, questions=[])
    except (ValueError, RecursionError, OSError) as exc:
        raise notes.NotesError(STORE_ERROR, 503) from exc


def _save(folder, data):
    friday_calls.atomic_write(folder / 'ask.json', json.dumps(data, allow_nan=False) + '\n')


def _current(data, ident):
    questions = data['questions']
    return (questions[-1] if questions and questions[-1]['id'] == ident and questions[-1]['state'] == 'asking'
            else None)


def _process(entry):
    return entry.get('owner_pid'), entry.get('registry_proc_start')


def _marked(helper, runtime):
    entry = next((row for row in runtime.entries() if row['id'] == helper['pane']), None)
    if not entry or not entry.get('friday_ask') or drafts._stamp(helper['pane'], runtime.run, GONE) != helper['stamp']:
        raise notes.NotesError(GONE, 409)
    return entry


def _entry(helper, runtime, *, clearing=False):
    entry = _marked(helper, runtime)
    if entry['agent'] != 'claude' or _process(entry) != (helper['pid'], helper['proc_start']):
        raise notes.NotesError(GONE, 409)
    if not clearing and helper_tabs.verified_thread(entry) != helper['thread']:
        raise notes.NotesError(GONE, 409)
    return entry


def _end(helper, runtime):
    def matches():
        try:
            if helper['thread'] is None:
                return _marked(helper, runtime)['agent'] in ('shell', 'claude')
            # A late /clear can replace the thread while preserving ownership of the Claude process.
            _entry(helper, runtime, clearing=True)
            return True
        except notes.NotesError:
            return False

    return drafts._end(helper, runtime, stamp_only=True, matches=matches)


def _discard_changed(data, runtime):
    helper = data['helper']
    if helper is None:
        return
    try:
        _entry(helper, runtime)
    except notes.NotesError:
        _end(helper, runtime)
        data['helper'] = None
        return True


def _launch_folder():
    folder = paths.friday_ask().resolve()
    if not drafts._claude_trusts(folder):
        raise notes.NotesError(drafts._trust_error(folder))
    return folder


def ask(question, call, now=None, *, runtime):
    question = _question(question)
    if not _matches(CALL_ID, call):
        raise notes.NotesError('Use a Friday call id.')
    folder = paths.friday_notes()
    with _locked(folder):
        now = drafts._clock(now, runtime)
        data = _load(folder, now)
        if data['questions'] and data['questions'][-1]['state'] == 'asking':
            raise notes.NotesError(PENDING, 409)
        if _discard_changed(data, runtime):
            _save(folder, data)
        if data['helper'] is None:
            _launch_folder()
        ident = f"A{data['next']}"
        data['next'] += 1
        data['questions'] = [*data['questions'][-19:], dict(
            id=ident, call=call, question=question, state='asking', reply=None, short=None,
            error=None, asked_at=now, replied_at=None)]
        _save(folder, data)
    runtime.spawn(lambda: _job(folder, ident, runtime))
    return {'id': ident, 'state': 'asking'}


def status(ident, now=None, *, runtime):
    if not _matches(QUESTION_ID, ident):
        raise notes.NotesError('Use a Claude question id.')
    data = _load(paths.friday_notes(), drafts._clock(now, runtime))
    for record in reversed(data['questions']):
        if record['id'] == ident:
            return {key: record[key] for key in ('id', 'state', 'short', 'error')}
    raise notes.NotesError('That Claude question is gone.', 404)


def _launch(folder, ident, call, runtime):
    launch_folder = _launch_folder()
    launch_folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _locked(folder), runtime.lock:
        data = _load(folder, runtime.clock())
        if _current(data, ident) is None:
            return

        def created(pane):
            data['helper'] = dict(pane=pane, stamp=drafts._stamp(pane, runtime.run), thread=None,
                                  pid=None, proc_start=None, call=call, used=False)
            _save(folder, data)

        drafts._make_pane(str(launch_folder), runtime.entries(), runtime.run, created,
                          profile=PROFILE, now=runtime.clock())
        runtime.invalidate()

    helper = data['helper']

    def active():
        return _current(_load(folder, runtime.clock()), ident) is not None

    def registered(thread):
        with _locked(folder), runtime.lock:
            data = _load(folder, runtime.clock())
            if _current(data, ident) is None or data['helper'] != helper:
                return False
            entry = _marked(helper, runtime)
            pid, start = _process(entry)
            bound = dict(helper, thread=thread, pid=pid, proc_start=start)
            if helper_tabs.verified_thread(entry) != thread or not _valid_helper(bound):
                raise notes.NotesError(GONE, 409)
            data['helper'] = bound
            _save(folder, data)
            return True

    drafts._launch(helper, str(launch_folder), runtime, profile=PROFILE, store_lock=lambda: _locked(folder),
                   still_wanted=active, save_thread=registered)


def _idle(entry, runtime):
    return entry.get('writable') and runtime.status(entry)['state'] == 'Idle'


def _clear(folder, ident, helper, runtime):
    with _locked(folder), runtime.lock:
        data = _load(folder, runtime.clock())
        if _current(data, ident) is None or data['helper'] != helper:
            return None
        entry = _entry(helper, runtime)
        if not _idle(entry, runtime):
            raise notes.NotesError(BUSY, 409)
        try:
            runtime.send(entry, '/clear')
        except terminal_input.DeliveryUncertain:
            pass  # The registry can prove Enter ran even if the screen redrew before the send receipt.

    def rebind():
        entry = _entry(helper, runtime, clearing=True)
        thread = helper_tabs.verified_thread(entry)
        return thread if thread and thread != helper['thread'] and _idle(entry, runtime) else None

    return drafts._poll(runtime, runtime.monotonic() + CLEAR_WAIT, rebind)


def _finish(folder, ident, runtime, *, cleanup=False, **changes):
    try:
        with _locked(folder):
            now = runtime.clock()
            data = _load(folder, now)
            record = _current(data, ident)
            if record is None:
                return
            if cleanup and data['helper'] is not None:
                try:
                    _end(data['helper'], runtime)
                    data['helper'] = None
                except notes.NotesError as exc:
                    logging.warning('Friday Ask cleanup: %s', type(exc).__name__)
            record.update(replied_at=now, **changes)
            _save(folder, data)
    except (notes.NotesError, OSError) as exc:
        logging.warning('Friday Ask store: %s', type(exc).__name__)


def _job(folder, ident, runtime):
    launching = False
    failure = 'The Claude helper did not start.'
    try:
        with _locked(folder):
            data = _load(folder, runtime.clock())
            record = _current(data, ident)
            if record is None:
                return
            if _discard_changed(data, runtime):
                _save(folder, data)
        call, question = record['call'], record['question']
        if data['helper'] is None:
            launching = True
            _launch(folder, ident, call, runtime)
            launching = False
            data = _load(folder, runtime.clock())
            if _current(data, ident) is None:
                return
        helper = data['helper']
        thread = helper['thread']
        if helper['call'] != call and helper['used']:
            failure = CLEAR_FAILED
            thread = _clear(folder, ident, helper, runtime)
            if thread is None:
                raise notes.NotesError(CLEAR_FAILED, 409)

        failure = 'The question did not reach Claude.'
        with _locked(folder), runtime.lock:
            data = _load(folder, runtime.clock())
            if _current(data, ident) is None or data['helper'] != helper:
                return
            updated = dict(helper, thread=thread, call=call, used=helper['used'] and helper['call'] == call)
            entry = _entry(updated, runtime)
            if updated != helper:
                data['helper'] = updated
                _save(folder, data)
            if not _idle(entry, runtime):
                raise notes.NotesError(BUSY, 409)
            read_reply = runtime.reply_reader(entry, question)
            # Once a send is attempted, require a fresh thread for any subsequent call.
            helper = updated
            if not helper['used']:
                helper['used'] = True
                data['helper'] = helper
                _save(folder, data)
            try:
                runtime.send(entry, question)
            except terminal_input.DeliveryUncertain:
                pass  # The exact prompt's reply is positive delivery evidence.

        failure = 'Claude’s reply could not be read.'
        next_check = runtime.monotonic() + 5

        def read():
            nonlocal next_check
            text = read_reply()
            if text or runtime.monotonic() >= next_check:
                _entry(helper, runtime)
                next_check = runtime.monotonic() + 5
            return text if text and text.strip() else None

        reply = drafts._poll(runtime, runtime.monotonic() + REPLY_WAIT, read)
        if reply is None:
            raise notes.NotesError(NO_REPLY, 409)
        short, _ = friday_think._short(reply)
        short = ' '.join(short.split()[:40])
        if not short:
            raise notes.NotesError(failure, 409)
        _finish(folder, ident, runtime, state='answered', reply=reply[:friday_think.REPLY_LIMIT], short=short)
    except Exception as exc:
        # A terminal exception can contain the question or reply. Log the type only.
        if not isinstance(exc, notes.NotesError):
            logging.warning('Friday Ask: %s', type(exc).__name__)
        error = str(exc) if isinstance(exc, notes.NotesError) else failure
        _finish(folder, ident, runtime, cleanup=launching, state='failed', error=error[:notes.DRAFT_ERROR_LIMIT])


def serve(handler, *, runtime_factory):
    try:
        if not command_history.friday_authorized(handler):
            handler.close_connection = True
            handler.respond(403, {'error': 'Friday access refused.'})
            return
        runtime = runtime_factory()
        if handler.command == 'POST':
            size = int(handler.headers.get('Content-Length', '0'))
            if not 0 < size <= 16 * 1024:
                raise notes.NotesError('The question is too large.', 413)
            body = command_history._body(handler)
            result = ask(body.get('question'), body.get('call'), runtime=runtime)
        else:
            ident = parse_qs(urlsplit(handler.path).query).get('id', [None])[0]
            result = status(ident, runtime=runtime)
        handler.respond(200, result)
    except notes.NotesError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (ValueError, RecursionError):
        handler.respond(400, {'error': 'Invalid Claude question request.'})
    except (OSError, RuntimeError):
        handler.respond(503, {'error': 'Claude Ask is unavailable.'})
