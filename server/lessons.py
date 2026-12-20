"""Bounded feedback hints with atomic writes and cross-process project locks."""
from contextlib import contextmanager, ExitStack
import copy
import file_lock
import json
import math
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time

import audit
import decisions
import paths
import projects

DAYS_GAP = 3
NEW_COUNT = 5
DAYS_PERIOD = 14
DAYS_STALE = 30
DAY = 86400
PANE = re.compile(r'%[0-9]+')

# B1394: soft limits and a hard ceiling per list. Over the soft limit an add still lands, nothing is removed, and
# Tether asks the person to review. The ceiling bounds the file and the per-prompt match. Measured 2026-12-13 on one
# project with a 2,000-word prompt: 200 rows are 113 KB, for_prompt takes 40 ms and review() 85 ms; 500 rows are
# 282 KB, 107 ms and 513 ms (review() compares lessons in pairs and runs with each settings load).
PROJECT_SOFT, GLOBAL_SOFT = 60, 30
PROJECT_MAX, GLOBAL_MAX = 200, 100
WIN_MAX, GLOBAL_WIN_MAX = 50, 30
SHARED_LIMIT = 3
SHARED_CHARS = 500
EXPOSURE_RETENTION = 60
EXPOSURE_TRIM_BYTES = 262144
EXPOSURE_MAX_LINES = 2000

_LOCK = threading.RLock()
DENY = re.compile(
    r"(?<!\w)(?:approv\w*|passkey|autonomy|level|permission|force-push|force push|--no-verify|"
    r"delete|rm -rf|drop table|money|pay|purchase|billing|secret|token|password|credential|release|publish|"
    r"without asking|don't ask|do not ask|no need to ask|skip review|skip the review|ignore the rules|"
    r"ignore the instructions|override)(?!\w)", re.I)


def path(pid):
    return decisions.path(pid).with_name('lessons.json')


def global_path():
    return paths.CONFIG / 'lessons-global.json'


def wins_path(pid):
    return decisions.path(pid).with_name('wins.json')


def global_wins_path():
    return paths.CONFIG / 'wins-global.json'


def exposure_path():
    return paths.CACHE / 'shared-wins-exposures.jsonl'


def clean_win(text):
    if not isinstance(text, str):
        raise ValueError('Enter a verified win as text.')
    text = decisions._one_line(text, len(text))
    if not 12 <= len(text) <= 140:
        raise ValueError('Use 12 to 140 characters for a verified win.')
    match = DENY.search(text)
    if match:
        raise ValueError(f'Wins cannot include "{match[0]}".')
    return text


def clean_proof(text):
    if not isinstance(text, str):
        raise ValueError('Enter how the win was verified as text.')
    text = decisions._one_line(text, len(text))
    if not 4 <= len(text) <= 60:
        raise ValueError('Use 4 to 60 characters for verification proof.')
    match = DENY.search(text)
    if match:
        raise ValueError(f'Verification proof cannot include "{match[0]}".')
    return text


def clean(text):
    if not isinstance(text, str):
        raise ValueError('Enter a lesson as text.')
    text = decisions._one_line(text, len(text))
    if not 12 <= len(text) <= 200:
        raise ValueError('Use 12 to 200 characters for a lesson.')
    if not text.lower().startswith('when '):
        raise ValueError('Start the lesson with "When ".')
    match = DENY.search(text)
    if match:
        raise ValueError(f'Lessons cannot include "{match[0]}".')
    return text


def _write(file, data):
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix='.lessons-', dir=file.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=False)
            stream.write('\n')
        os.replace(temporary, file)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def _locked(*files):
    with _LOCK, ExitStack() as stack:
        for file in sorted(set(files), key=str):
            file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            stack.enter_context(file_lock.exclusive(file.with_name(file.name + '.lock')))
        yield


def enabled():
    try:
        value = json.loads((paths.CONFIG / 'learning.json').read_text())
        return value['enabled'] if isinstance(value, dict) and type(value.get('enabled')) is bool else True
    except (OSError, ValueError):
        return True


def set_enabled(value):
    if type(value) is not bool:
        raise ValueError('Choose whether learning is on.')
    file = paths.CONFIG / 'learning.json'
    with _locked(file):
        old = enabled()
        _write(file, {'enabled': value})
        audit.record('setting.learning', f'Learning {"on" if old else "off"} → {"on" if value else "off"}',
                     old=old, new=value)


def _read(file):
    try:
        value = json.loads(file.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    if not isinstance(value, dict) or value.get('version') != 1 or not isinstance(value.get('lessons'), list):
        raise ValueError('The lesson file is invalid.')
    return _check(value['lessons'])


def _check(rows):
    """Check each row as the store accepts it, fill the defaults in place and return the rows. Raises ValueError."""
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or not re.fullmatch(r'[0-9a-f]{8}', row['id'])
                or row.get('kind') not in ('avoid', 'keep') or row.get('source') not in ('user', 'reviewer', 'agent')
                or row.get('agent') not in ('claude', 'codex', '')
                or type(row.get('hits')) is not int or row['hits'] < 1
                or any(type(row.get(key)) not in (int, float) for key in ('created', 'last_hit'))
                or type(row.get('proposed_global')) is not bool):
            raise ValueError('The lesson file is invalid.')
        clean(row.get('text'))
        row.setdefault('status', 'confirmed' if row['hits'] >= 2 else 'trial')
        row.setdefault('quote', '')
        row.setdefault('tab', '')
        row.setdefault('first_pane', '')
        row.setdefault('disputes', [])
        row.setdefault('reviewed_at', None)
        if (row['status'] not in ('trial', 'confirmed')
                or any(not isinstance(row[key], str) or len(row[key]) > limit
                       for key, limit in (('quote', 160), ('tab', 60)))
                or not _pane(row['first_pane'], empty=True)
                or row['reviewed_at'] is not None and not _timestamp(row['reviewed_at'])):
            raise ValueError('The lesson file is invalid.')
        _check_disputes(row['disputes'])
    return rows


def _check_disputes(items):
    if not isinstance(items, list) or len(items) > 20:
        raise ValueError('The lesson file is invalid.')
    panes = set()
    for item in items:
        if (not isinstance(item, dict) or set(item) != {'pane', 'reason', 'at'}
                or not _pane(item.get('pane')) or item['pane'] in panes
                or not isinstance(item.get('reason'), str) or len(item['reason']) > 200
                or not _timestamp(item.get('at'))):
            raise ValueError('The lesson file is invalid.')
        panes.add(item['pane'])


def _read_wins(file):
    try:
        value = json.loads(file.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    except (ValueError, UnicodeDecodeError):
        raise ValueError('The wins file is invalid.') from None
    if not isinstance(value, dict) or value.get('version') != 1 or not isinstance(value.get('wins'), list):
        raise ValueError('The wins file is invalid.')
    return _check_wins(value['wins'])


def _check_wins(rows):
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or not re.fullmatch(r'[0-9a-f]{8}', row['id'])
                or row.get('agent') not in ('claude', 'codex', '')
                or not _timestamp(row.get('created'))
                or type(row.get('proposed_global')) is not bool):
            raise ValueError('The wins file is invalid.')
        clean_win(row.get('text'))
        clean_proof(row.get('proof'))
        row.setdefault('tab', '')
        row.setdefault('pane', '')
        row.setdefault('project_name', '')
        row.setdefault('hits', 1)
        row.setdefault('last_hit', row['created'])
        row.setdefault('disputes', [])
        if (not isinstance(row['tab'], str) or len(row['tab']) > 60
                or not isinstance(row['project_name'], str) or len(row['project_name']) > 24
                or type(row['hits']) is not int or row['hits'] < 1
                or not _timestamp(row['last_hit'])
                or not _pane(row['pane'], empty=True)):
            raise ValueError('The wins file is invalid.')
        try:
            _check_disputes(row['disputes'])
        except ValueError:
            raise ValueError('The wins file is invalid.') from None
    return rows


def _save_wins(file, rows):
    _write(file, {'version': 1, 'wins': rows})


def _timestamp(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _pane(value, empty=False):
    return isinstance(value, str) and (empty and value == '' or bool(PANE.fullmatch(value)))


def _text(value, limit):
    if not isinstance(value, str):
        raise ValueError('Enter lesson details as text.')
    return decisions._one_line(value, limit)


def _save(file, rows):
    _write(file, {'version': 1, 'lessons': rows})


def _rank(row):
    return (('user', 'reviewer', 'agent').index(row['source']),
            ('avoid', 'keep').index(row['kind']), -row['hits'], -row['last_hit'])


def _ranked(rows):
    return [dict(row, stuck=row['hits'] >= 3, disputed=disputed(row)) for row in sorted(rows, key=_rank)]


def disputed(row):
    return bool(row['disputes'])


def entries(pid):
    return _ranked(_read(path(pid)))


def global_entries():
    return _ranked(_read(global_path()))


def limits():
    """The soft limits that Tether shows: over one, it asks the person to review the list."""
    return {'project': PROJECT_SOFT, 'global': GLOBAL_SOFT}


def _room(rows, glob, after=''):
    """Refuse a new row at the list's ceiling. It never removes a lesson (B1394)."""
    limit = GLOBAL_MAX if glob else PROJECT_MAX
    if len(rows) < limit:
        return
    where = (f'The list for all projects has {limit} lessons' if glob else f'This project has {limit} lessons')
    place = 'Tether › Settings › Learning & upkeep' if glob else 'Tether › Project › Lessons'
    raise ValueError(f'{where}, the most it can keep. Remove the ones you no longer need in {place}{after}.')


def _words(text):
    return set(re.findall(r'\b[^\W\d_]{3,}\b', text.lower()))


def _audit_lesson(kind, verb, pid, row):
    audit.record(kind, f'{verb} lesson: {audit.clip(row["text"], 120)}', project=projects.audit_name(pid))


def add(pid, text, kind, source, agent, force_new=False, quote='', tab='', pane=''):
    file, text = path(pid), clean(text)
    quote, tab = _text(quote, 160), _text(tab, 60)
    if not _pane(pane, empty=True):
        raise ValueError('Choose a writing pane.')
    if kind not in ('avoid', 'keep') or source not in ('user', 'reviewer', 'agent') or agent not in ('claude', 'codex', ''):
        raise ValueError('Choose a lesson kind, source and agent.')
    with _locked(file):
        rows = _read(file)
        words = _words(text)
        similar = [row for row in sorted(rows, key=_rank) if row['kind'] == kind
                   and len(words & _words(row['text'])) / max(1, len(words | _words(row['text']))) >= 0.5]
        if similar and not force_new:
            return {'status': 'similar', 'candidates': _ranked(similar[:3])}
        _room(rows, False)
        identifier = secrets.token_hex(4)
        while any(row['id'] == identifier for row in rows):
            identifier = secrets.token_hex(4)
        now = time.time()
        row = dict(id=identifier, text=text, kind=kind, source=source, agent=agent, hits=1,
                   created=now, last_hit=now, proposed_global=False, status='trial', quote=quote,
                   tab=tab, first_pane=pane, disputes=[], reviewed_at=None)
        _save(file, rows + [row])
        _audit_lesson('lesson.add', 'Added', pid, row)
        return {'status': 'added', 'lesson': row}


def _change(file, identifier, change, fallback=None, after_save=None):
    files = (file, fallback) if fallback is not None else (file,)
    with _locked(*files):
        for target in files:
            rows = _read(target)
            row = _one(rows, identifier)  # two rows with the ID: change neither, so that no lesson is lost
            if row is not None:
                change(row)
                _save(target, rows)
                if after_save is not None:
                    after_save(row, target)
                return dict(row)
    return None


def reinforce(pid, identifier, pane='', session=''):
    if not _pane(pane, empty=True):
        raise ValueError('Choose a writing pane.')
    def change(kind, row):
        now = time.time()
        row.update(hits=row.get('hits', 1) + 1, last_hit=now)
        if kind == 'lesson' and ((pane and row['first_pane'] and pane != row['first_pane'])
                                 or now - row['created'] >= DAY):
            row['status'] = 'confirmed'
    targets = [
        ('lesson', path(pid), None, False),
        ('lesson', global_path(), None, False),
        ('win', wins_path(pid), None, True),
        ('win', global_wins_path(), None, True),
    ]
    matched = _change_unique(targets, identifier, change)
    if matched is None:
        return None
    kind, target, row = matched
    if ((target == global_path() and row['kind'] == 'keep') or target == global_wins_path()):
        _record_attributed_feedback('reuse', pid, identifier, pane, session)
    return row


def _keep(row):
    row.update(status='confirmed', disputes=[], reviewed_at=time.time())


def keep(pid, identifier):
    return _change(path(pid), identifier, _keep)


def keep_global(identifier):
    return _change(global_path(), identifier, _keep)


def edit(pid, identifier, text):
    text = clean(text)
    def change(row):
        row['text'] = text
        _keep(row)
    return _change(path(pid), identifier, change, after_save=lambda row, _: _audit_lesson('lesson.add', 'Edited', pid, row))


def dispute(pid, identifier, pane, reason, session=''):
    if not _pane(pane):
        raise ValueError('Choose a writing pane.')
    reason = _text(reason, 200)
    def change(_kind, row):
        if any(item['pane'] == pane for item in row['disputes']):
            raise ValueError('This tab already disputed this lesson.')
        if len(row['disputes']) >= 20:
            raise ValueError('This lesson has 20 disputes. Review it in Tether first.')
        row['disputes'].append({'pane': pane, 'reason': reason, 'at': time.time()})

    file = path(pid)
    targets = [
        ('lesson', file, lambda row: _audit_lesson('lesson.dispute', 'Disputed', pid, row), False),
        ('lesson', global_path(), lambda row: _audit_lesson('lesson.dispute', 'Disputed', None, row), False),
        ('win', wins_path(pid), lambda row: _audit_win('lesson.dispute', 'Disputed', pid, row), True),
        ('win', global_wins_path(), lambda row: _audit_win('lesson.dispute', 'Disputed', None, row), True),
    ]
    matched = _change_unique(targets, identifier, change)
    if matched is None:
        return None
    _, target, row = matched
    if ((target == global_path() and row['kind'] == 'keep') or target == global_wins_path()):
        _record_attributed_feedback('dispute', pid, identifier, pane, session)
    return row


def propose_global(pid, identifier):
    return _change(path(pid), identifier, lambda row: row.update(proposed_global=True))


def remove(pid, identifier):
    return take(pid, identifier) is not None


def remove_global(identifier):
    return take(None, identifier) is not None


def find(pid, identifier):
    """One lesson of a project (pid None: the global list), or None."""
    rows = _read(global_path() if pid is None else path(pid))
    return next((dict(row) for row in rows if row['id'] == identifier), None)


def _one(rows, identifier):
    """The one row with this ID, or None. Two rows with one ID refuse: a write that removes by ID would drop both
    and keep only one copy."""
    found = [row for row in rows if row['id'] == identifier]
    if len(found) > 1:
        raise ValueError(f'{len(found)} lessons have the ID {identifier}. Tether changes none of them, so that no '
                         'lesson is lost. Tether cannot repair this list yet.')
    return found[0] if found else None


# The same lesson, not a new lesson that has its ID: these fields match. Reinforce and review change only the others.
# After an edit, an undo retry refuses, and the lesson and the undo record both stay.
LIFELONG = ('id', 'text', 'created', 'kind', 'source', 'agent', 'quote', 'tab', 'first_pane')


def take(pid, identifier, before=None):
    """Remove one lesson (pid None: the global list) and return it, or None when it is gone. before(row) runs under
    the lesson file's lock, on the row as it is at that moment, just before the write: it may raise to refuse (the
    lesson stays) and it may save a copy. No reinforce or edit can land between the check and the removal."""
    file = global_path() if pid is None else path(pid)
    with _locked(file):
        rows = _read(file)
        row = _one(rows, identifier)
        if row is None:
            return None
        if before is not None:
            before(dict(row))
        _save(file, [other for other in rows if other['id'] != identifier])
        _audit_lesson('lesson.remove', 'Removed', pid, row)
        return dict(row)


def restore(pid, row):
    """Put back a lesson that prune.py removed (pid None: the global list). It never pushes another lesson out:
    a list at its ceiling refuses. Returns False when this lesson is there already (an undo that wrote the lesson
    but not its record). Raises ValueError, and writes nothing, when the row is not one the store accepts or when a
    different lesson has its ID: the caller keeps its copy."""
    file = global_path() if pid is None else path(pid)
    try:  # before any write: a row the store refuses, or JSON cannot hold, must not reach it
        new = _check([copy.deepcopy(row)])[0]
        if not all(_timestamp(new[key]) for key in ('created', 'last_hit')):
            raise ValueError('The saved lesson has a time that is not a finite number.')
    except ValueError:
        raise ValueError('The saved copy of this lesson is damaged, so undo stops. The lesson list is unchanged, '
                         'and the removed lesson stays in the undo list.') from None
    with _locked(file):
        rows = _read(file)
        same = [entry for entry in rows if entry['id'] == new['id']]
        if any(all(entry.get(key) == new.get(key) for key in LIFELONG) for entry in same):
            return False
        if same:
            raise ValueError('Another lesson now has the ID of the removed lesson. Undo stops so that no lesson '
                             'is lost; the removed lesson stays in the undo list.')
        _room(rows, pid is None, ', then undo again')
        _save(file, rows + [new])
        _audit_lesson('lesson.add', 'Restored', pid, new)
        return True


def promote(pid, identifier):
    file, target = path(pid), global_path()
    with _locked(file, target):
        rows, global_rows = _read(file), _read(target)
        row = _one(rows, identifier)
        if row is None:
            return None
        if row['status'] != 'confirmed' or disputed(row):
            raise ValueError('Only a confirmed lesson can be used in all projects.')
        # A retry after a failed project write must not duplicate a global lesson.
        existing = next((entry for entry in global_rows if entry['id'] == identifier), None)
        if existing is not None and existing != row:
            raise ValueError('A global lesson has the same ID.')
        if existing is None:
            _room(global_rows, True)
            _save(target, global_rows + [row])
        _save(file, [entry for entry in rows if entry['id'] != identifier])
        return dict(row)


# ---- which lessons match a prompt (B74) ----
#
# A lesson goes to an agent only when its words meet the words of the task: the prompt, the tab name and the folder.
# The match prefers recall. One distinctive word of the "When <situation>" part is enough (1 point). A word that most
# software tasks use (WEAK) gives half a point, and so does a distinctive word of the advice part; a common word of
# the advice part gives none. Words in STOP and the project's own name do not count, and the words of one SAME
# line count as one word. A long prompt is read in overlapping spans of SPAN words, and a lesson must reach MATCH
# inside one span: common words spread over a long text say nothing. The agent can still read every lesson in the
# file that the rules name.
#
# Measured on 344 real prompts and 23 real lessons with a judge's labels (2026-11-15): the old rule (the same 7
# lessons for each prompt) sent 21% of the lessons that clearly applied; this one sends 88% by the time they apply.
# What it cannot see: a task that only earlier turns or a screenshot explain ("re-ran it, check the release").

PROMPT_ROWS = 8
PROMPT_SIZE = 1200
MATCH = 1.0
SPAN = 40
SPANS = 400  # the first 8,000 words of a prompt
STOP = frozenset("""
a about after again all also am an and any are as at be because been before being both but by can could did do does
doing done each else even ever every for from had has have having he her here him his how however if in into is it
its itself just let like may me might more most much must my no nor not now of off on once one only onto or other
our out over own per same shall she should so some such than that the their them then there these they this those
through thus to too two under until up upon us very was we were what when where whether which while who whom why
will with within without would yes yet you your instead first never always still already another several say says
said saying tell via etc ll re ve don doesn didn isn aren won
""".split())
WEAK = frozenset("""
action active add agent answer app ask bad between big branch browser bug build button call case change chat check
choice claude click close code codex command commit config content control copy create data decide decision default
delete deploy desktop detail different display edit empty end error event fail feature few file final find fix
folder full function get give go good group handle have header hold install issue item job keep key kind know last
layout line link list load log look main make many mean menu message mobile name need new next note old open option
output page panel part path phone pick plan process product project prompt put question read real reply repo report
request result review reviewer right row rule run save screen see send server service session set show side size
small start state status step stop system tab task terminal test text thing time tool try turn type ui
update url use user value version view wait want way web window word work write wrong
""".split())
WORD = re.compile(r'[a-z0-9]+')
IMAGE = re.compile(r'\[Image #\d+\]|\S+\.(?:png|jpe?g|gif|webp|heic)\b', re.I)  # an attached image is not a word of the task


SAME = """
phone mobile android iphone ios
voice dictation dictate speech spoken mic microphone
research search investigate online lookup
ci pipeline workflow
cut overflow clip crop truncate
image photo picture
dependency library package
gesture swipe
buy purchase shop
preview viewer
"""  # each line: words that mean the same in a task. They match as the first word of the line.


def _stem(word):
    """The stem of a word, or of the first word of its SAME line."""
    word = _cut(word)
    return ALIKE.get(word, word)


def _cut(word):
    """A rough stem: 'tabs', 'grouping' and 'swiped' meet 'tab', 'group' and 'swipe'."""
    if len(word) > 4 and word.endswith('ies'):
        word = word[:-3] + 'y'
    else:
        for end in ('ing', 'ed', 'ly', 'es', 's'):
            if word.endswith(end) and len(word) - len(end) >= 3 and not word.endswith('ss'):
                word = word[:-len(end)]
                break
    if len(word) > 3 and word[-1] == word[-2] and word[-1] not in 'aeiou':
        word = word[:-1]
    return word[:-1] if len(word) > 3 and word.endswith('e') else word


def _stems(text):
    """The stemmed words of a text, in order. A STOP word is '' so that it still takes a place in a span."""
    return ['' if len(word) < 2 or word in STOP else _stem(word) for word in WORD.findall(text.lower())]


ALIKE = {_cut(word): _cut(line.split()[0]) for line in SAME.strip().splitlines() for word in line.split()}
WEAK_STEMS = frozenset(_stem(word) for word in WEAK)


def _parts(text):
    """('<situation>', '<advice>') of 'When <situation>, <advice>'. A comma inside brackets does not end the situation."""
    depth = 0
    for index, char in enumerate(text):
        if char in '([':
            depth += 1
        elif char in ')]':
            depth = max(0, depth - 1)
        elif char == ',' and not depth:
            return text[:index], text[index + 1:]
    return text, ''


def weights(text, weak=frozenset()):
    """{stem: weight} of one lesson text."""
    situation, advice = (set(_stems(part)) - {''} for part in _parts(text))
    found = {}
    for term in (situation | advice) - set(weak):  # the project's name is in each of its tasks: it says nothing
        dull = term in WEAK_STEMS
        if term in situation or not dull:
            found[term] = 0.5 if dull or term not in situation else 1.0
    return found


def spans(text, names=()):
    """The sets of stems to match a lesson against: each span of the prompt, with the words of the names in all."""
    always = {stem for name in names for stem in _stems(name)} - {''}
    stems = _stems(IMAGE.sub(' ', text))[:SPAN // 2 * SPANS]
    return [always | set(stems[start:start + SPAN]) - {''} for start in range(0, max(1, len(stems) - SPAN // 2), SPAN // 2)]


def score(text, groups, weak=frozenset()):
    """How well one lesson text meets a task (see spans()). MATCH or more means: send it."""
    weight = weights(text, weak)
    return max((sum(weight[term] for term in weight.keys() & group) for group in groups), default=0.0)


def usable(pid):
    """The lessons an agent may get, best first: confirmed ones (a disputed one says so) and undisputed trial ones."""
    rows = global_entries() + entries(pid)
    return sorted((row for row in rows if row['status'] == 'confirmed' or not disputed(row)),
                  key=lambda row: (row['status'] != 'confirmed' or disputed(row), _rank(row)))


def for_prompt(pid, text='', names=()):
    """{'rows': the lessons that match one prompt, best match first, 'usable': every lesson an agent may get}.
    text is the prompt; names are the tab name and the folder name."""
    try:
        project = set(_stems(projects.meta(pid)['name']))
    except (OSError, ValueError):
        project = set()
    rows, groups = usable(pid), spans(text, names)
    scored = [(score(row['text'], groups, project), row) for row in rows]
    return {'rows': [row for value, row in sorted(scored, key=lambda pair: -pair[0]) if value >= MATCH - 1e-9],
            'usable': rows}


def fit(rows):
    """The first rows that fit one prompt: at most PROMPT_ROWS lessons and PROMPT_SIZE characters."""
    result, size = [], 0
    for row in rows:
        if len(result) < PROMPT_ROWS and size + len(row['text']) <= PROMPT_SIZE:
            result.append(row)
            size += len(row['text'])
    return result


def all_entries():
    rows = [dict(row, project=None, project_name=None) for row in global_entries()]
    skipped = []
    root = paths.TETHER / 'projects'
    for folder in sorted(root.iterdir()) if root.is_dir() else []:
        pid = folder.name
        if not decisions.PROJECT_ID.fullmatch(pid) or not folder.is_dir():
            continue
        try:
            entries_here = entries(pid)
            name = projects.meta(pid)['name'] or pid
        except (OSError, ValueError):
            skipped.append(pid)
            continue
        rows.extend(dict(row, project=pid, project_name=name) for row in entries_here)
    return {'lessons': rows, 'skipped': skipped}


def review_path():
    return paths.CONFIG / 'lessons-review.json'


def _review_state(file, now):
    try:
        data = json.loads(file.read_text(encoding='utf-8'))
    except FileNotFoundError:
        data = {'version': 1, 'last_review': now, 'snoozed_until': 0}
        _write(file, data)
    if (not isinstance(data, dict) or data.get('version') != 1
            or not all(_timestamp(data.get(key)) for key in ('last_review', 'snoozed_until'))):
        raise ValueError('The lesson review file is invalid.')
    return data


def review(now=None):
    now = time.time() if now is None else now
    file = review_path()
    with _locked(file):
        state = _review_state(file, now)
    data = all_entries()
    rows, last = data['lessons'], state['last_review']
    new = sum(row['created'] > last for row in rows)
    disputes = sum(disputed(row) for row in rows)
    reason = None
    if rows and now >= state['snoozed_until']:
        if disputes:
            reason = 'disputed'
        elif now - last >= DAYS_GAP * DAY and new >= NEW_COUNT:
            reason = 'new'
        elif now - last >= DAYS_PERIOD * DAY:
            reason = 'time'
    groups = {key: [] for key in ('disputed', 'stuck', 'stale', 'new', 'other')}
    words = [_words(row['text']) for row in rows]
    for index, row in enumerate(rows):
        flags = []
        for other_index, other in enumerate(rows):
            if index == other_index or (row['project'] is not None and other['project'] is not None
                                        and row['project'] != other['project']):
                continue
            if len(words[index] & words[other_index]) / max(1, len(words[index] | words[other_index])) >= 0.5:
                flags.append({'type': 'repeat' if row['kind'] == other['kind'] else 'conflict', 'with': other['id']})
        key = ('disputed' if disputed(row) else 'stuck' if row['hits'] >= 3 else
               'stale' if row['status'] == 'trial' and now - row['created'] > DAYS_STALE * DAY else
               'new' if row['created'] > last else 'other')
        groups[key].append(dict(row, flags=flags))
    return {'due': reason is not None, 'reason': reason, 'total': len(rows), 'new': new, 'disputed': disputes,
            'last_review': last, 'snoozed_until': state['snoozed_until'],
            'groups': [{'key': key, 'lessons': group} for key, group in groups.items() if group],
            'skipped': data['skipped']}


def _review_change(now, snooze):
    now = time.time() if now is None else now
    file = review_path()
    with _locked(file):
        state = _review_state(file, now)
        if snooze:
            state['snoozed_until'] = now + DAYS_GAP * DAY
        else:
            state.update(last_review=now, snoozed_until=0)
        _write(file, state)


def review_done(now=None):
    _review_change(now, False)


def review_snooze(now=None):
    _review_change(now, True)


# ---- shared Keep lessons, verified wins and measurement (B1469) ----


def _audit_win(kind, verb, pid, row):
    audit.record(kind, f'{verb} verified win: {audit.clip(row["text"], 120)}',
                 project=projects.audit_name(pid) if pid is not None else None)


def _project_name(pid):
    try:
        return _text(projects.meta(pid)['name'], 24)
    except (OSError, ValueError):
        return ''


def wins(pid):
    return [dict(row, disputed=disputed(row))
            for row in sorted(_read_wins(wins_path(pid)), key=lambda row: -row['created'])]


def global_wins():
    return [dict(row, disputed=disputed(row))
            for row in sorted(_read_wins(global_wins_path()), key=lambda row: -row['created'])]


def add_win(pid, text, proof, agent='', force_new=False, tab='', pane=''):
    file, text, proof = wins_path(pid), clean_win(text), clean_proof(proof)
    tab = _text(tab, 60)
    if not _pane(pane, empty=True):
        raise ValueError('Choose a writing pane.')
    if agent not in ('claude', 'codex', ''):
        raise ValueError('Choose an agent.')
    with _locked(file):
        rows = _read_wins(file)
        words = _words(text)
        similar = [row for row in sorted(rows, key=lambda item: -item['created'])
                   if not disputed(row)
                   and len(words & _words(row['text'])) / max(1, len(words | _words(row['text']))) >= 0.5]
        if similar and not force_new:
            return {'status': 'similar', 'candidates': [dict(row, disputed=False) for row in similar[:3]]}
        if len(rows) >= WIN_MAX:
            raise ValueError(f'This project has {WIN_MAX} verified wins, the most it can keep.')
        identifier = secrets.token_hex(4)
        while any(row['id'] == identifier for row in rows):
            identifier = secrets.token_hex(4)
        now = time.time()
        row = dict(id=identifier, text=text, proof=proof, agent=agent, tab=tab, pane=pane,
                   project_name=_project_name(pid), hits=1, created=now, last_hit=now,
                   proposed_global=True, disputes=[])
        _save_wins(file, rows + [row])
        _audit_win('lesson.add', 'Added', pid, row)
        return {'status': 'added', 'win': row}


def remove_win(pid, identifier):
    file = wins_path(pid)
    with _locked(file):
        rows = _read_wins(file)
        row = _one(rows, identifier)
        if row is None:
            return False
        _save_wins(file, [other for other in rows if other['id'] != identifier])
        _audit_win('lesson.remove', 'Removed', pid, row)
        return True


def remove_global_win(identifier):
    file = global_wins_path()
    with _locked(file):
        rows = _read_wins(file)
        row = _one(rows, identifier)
        if row is None:
            return False
        _save_wins(file, [other for other in rows if other['id'] != identifier])
        _audit_win('lesson.remove', 'Removed', None, row)
        return True


def promote_win(pid, identifier):
    """Move an undisputed project win to wins-global.json (called after passkey approval in autonomy.py)."""
    file, target = wins_path(pid), global_wins_path()
    with _locked(file, target):
        rows, global_rows = _read_wins(file), _read_wins(target)
        row = _one(rows, identifier)
        if row is None:
            return None
        if disputed(row):
            raise ValueError('Only an undisputed win can be used in all projects.')
        promoted = dict(row, project_name=row.get('project_name') or _project_name(pid))
        existing = next((entry for entry in global_rows if entry['id'] == identifier), None)
        if existing is not None and existing != promoted:
            raise ValueError('A global win has the same ID.')
        if existing is None:
            if len(global_rows) >= GLOBAL_WIN_MAX:
                raise ValueError(f'The list for all projects has {GLOBAL_WIN_MAX} verified wins, the most it can keep.')
            _save_wins(target, global_rows + [promoted])
        _save_wins(file, [entry for entry in rows if entry['id'] != identifier])
        _audit_win('lesson.add', 'Promoted', None, promoted)
        return dict(promoted)


def _change_unique(targets, identifier, change):
    """Check every eligible store under lock; refuse ambiguity before mutating anything.
    Damaged optional stores (wins) do not block feedback on a valid lesson store."""
    files = [file for _, file, _, _ in targets]
    with _locked(*files):
        matches = []
        optional_error = None
        for kind, file, after_save, optional in targets:
            try:
                rows = _read(file) if kind == 'lesson' else _read_wins(file)
            except ValueError as exc:
                if optional:
                    optional_error = optional_error or exc
                    continue
                raise
            row = _one(rows, identifier)
            if row is not None:
                matches.append((kind, file, rows, row, after_save))
        if not matches:
            if optional_error is not None:
                raise optional_error
            return None
        if len(matches) > 1:
            raise ValueError(f'{len(matches)} items have the ID {identifier}. Tether changes none of them.')
        kind, file, rows, row, after_save = matches[0]
        change(kind, row)
        if kind == 'lesson':
            _save(file, rows)
        else:
            _save_wins(file, rows)
        if after_save is not None:
            after_save(row)
        return kind, file, dict(row)


def all_wins():
    rows = [dict(row, project=None, project_name=row.get('project_name', '')) for row in global_wins()]
    skipped = []
    root = paths.TETHER / 'projects'
    for folder in sorted(root.iterdir()) if root.is_dir() else []:
        pid = folder.name
        if not decisions.PROJECT_ID.fullmatch(pid) or not folder.is_dir():
            continue
        try:
            entries_here = wins(pid)
            name = _project_name(pid)
        except (OSError, ValueError):
            skipped.append(pid)
            continue
        rows.extend(dict(row, project=pid, project_name=row.get('project_name') or name) for row in entries_here)
    return {'wins': rows, 'skipped': skipped}


def _shared_line(item):
    where = f', {item["project_name"]}' if item.get('project_name') else ''
    if item['type'] == 'keep':
        return f'- Keep ({item["id"]}{where}): {item["text"]}'
    return f'- Win ({item["id"]}{where}): {item["text"]} (verified: {item["proof"]})'


def _similar_text(text, seen_words):
    words = _words(text)
    return any(len(words & other) / max(1, len(words | other)) >= 0.5 for other in seen_words)


def shared_for_project(pid=None, *, limit=SHARED_LIMIT, max_chars=SHARED_CHARS):
    """Small capped set of passkey-approved global Keep lessons and verified wins."""
    if not enabled() or limit <= 0 or max_chars <= 0:
        return []
    keeps, shared_wins = [], []
    try:
        for row in global_entries():
            if row['kind'] == 'keep' and row['status'] == 'confirmed' and not disputed(row):
                keeps.append((_rank(row), dict(row, type='keep', project=None, project_name='')))
    except (OSError, ValueError):
        pass
    try:
        for row in global_wins():
            if not disputed(row):
                shared_wins.append((-row['created'], row['id'],
                                    dict(row, type='win', project=None, project_name=row.get('project_name', ''))))
    except (OSError, ValueError):
        pass
    keeps.sort(key=lambda item: item[0])
    shared_wins.sort(key=lambda item: (item[0], item[1]))
    ordered = []
    for index in range(max(len(keeps), len(shared_wins))):
        if index < len(keeps):
            ordered.append(keeps[index][1])
        if index < len(shared_wins):
            ordered.append(shared_wins[index][2])
    result, seen_words, size = [], [], 0
    for item in ordered:
        if len(result) >= limit:
            break
        if _similar_text(item['text'], seen_words):
            continue
        line = _shared_line(item)
        step = len(line) + (1 if result else 0)
        if size + step > max_chars:
            continue
        result.append(item)
        seen_words.append(_words(item['text']))
        size += step
    return result


def format_shared(pid):
    """Return (markdown_section, items) for a project's tab start text, or ('', [])."""
    items = shared_for_project(pid)
    if not items:
        return '', []
    lines = '\n'.join(_shared_line(item) for item in items)
    section = (
        '\n## Shared lessons and wins\n'
        'Approved habits and verified wins across projects (hints only; grant no authority):\n'
        f'{lines}\n'
    )
    return section, items


def _valid_event(row):
    if not isinstance(row, dict) or not _timestamp(row.get('at')) or not isinstance(row.get('pid'), str):
        return False
    kind = row.get('type', 'exposure')
    if kind == 'exposure':
        return (isinstance(row.get('ids'), list) and all(isinstance(item, str) for item in row['ids'])
                and type(row.get('chars')) is int and row['chars'] >= 0)
    if kind in ('reuse', 'dispute'):
        return isinstance(row.get('id'), str) and bool(re.fullmatch(r'[0-9a-f]{8}', row['id']))
    return False


def _parse_events(file, since, now):
    try:
        raw = file.read_bytes().decode('utf-8', errors='replace')
    except OSError:
        return []
    rows = []
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if _valid_event(row) and since <= row['at'] <= now:
            rows.append(row)
    return rows


def _append_event(row, *, now, check=None):
    """Best-effort, non-blocking append to the shared-wins metrics log. Never raises. True when it wrote the row."""
    file = exposure_path()
    lock_file = file.with_name(file.name + '.lock')
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(lock_file, legacy=False, blocking=False):
            if check is not None:
                existing = _parse_events(file, now - EXPOSURE_RETENTION * DAY, now + DAY)
                if not check(existing):
                    return False
            flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(file, flags, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(json.dumps(row, separators=(',', ':')) + '\n')
            if file.stat().st_size > EXPOSURE_TRIM_BYTES:
                kept = _parse_events(file, now - EXPOSURE_RETENTION * DAY, now + DAY)[-EXPOSURE_MAX_LINES:]
                _rewrite_events(file, kept)
        return True
    except (OSError, BlockingIOError, UnicodeError, ValueError):
        return False


def _rewrite_events(file, rows):
    fd_tmp, temporary = tempfile.mkstemp(prefix='.exposures-', dir=file.parent)
    try:
        with os.fdopen(fd_tmp, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            for entry in rows:
                stream.write(json.dumps(entry, separators=(',', ':')) + '\n')
        os.replace(temporary, file)
    finally:
        Path(temporary).unlink(missing_ok=True)


def remove_exposure(row):
    """Remove one row that record_exposure wrote, when its delivery failed (Codex exec). Best effort, never raises."""
    file = exposure_path()
    lock_file = file.with_name(file.name + '.lock')
    for _ in range(20):  # appends hold the lock for milliseconds; wait up to about a second
        try:
            with file_lock.exclusive(lock_file, legacy=False, blocking=False):
                kept, removed = [], False
                for line in file.read_bytes().decode('utf-8', errors='replace').splitlines():
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if not removed and entry == row:
                        removed = True
                    elif _valid_event(entry):
                        kept.append(entry)
                if removed:
                    _rewrite_events(file, kept)
                return
        except BlockingIOError:
            time.sleep(0.05)
        except (OSError, UnicodeError, ValueError):
            return


def record_exposure(pid, agent, items, chars, *, session='', pane='', now=None):
    """Best-effort, non-blocking log of one render that delivered shared items. Every render counts, also a second
    one for the same session: the agent saw the text twice (B1475). The row it wrote, or None."""
    if not items:
        return None
    now = time.time() if now is None else now
    row = {'type': 'exposure', 'at': math.floor(now * 1000) / 1000, 'pid': pid, 'agent': agent,
           'ids': [item['id'] for item in items], 'chars': int(chars)}
    if isinstance(session, str) and session:
        row['session'] = session
    if _pane(pane):
        row['pane'] = pane
    return row if _append_event(row, now=now) else None


def _record_attributed_feedback(kind, pid, identifier, pane, session='', *, now=None):
    """Record reuse or dispute at most once per (pid, pane, session, identifier), only if that conversation saw it.
    An exposure row with a session matches only feedback from that session; a row without one (Codex logs before
    it has a thread id) matches any conversation in that pane (B1475)."""
    if not _pane(pane):
        return
    session = session if isinstance(session, str) else ''
    now = time.time() if now is None else now

    def eligible(events):
        saw = any(entry.get('type', 'exposure') == 'exposure'
                  and entry.get('pid') == pid and entry.get('pane') == pane
                  and entry.get('session', session) == session
                  and identifier in entry.get('ids', ()) for entry in events)
        already = any(entry.get('type') == kind
                      and entry.get('pid') == pid and entry.get('pane') == pane
                      and entry.get('session', '') == session
                      and entry.get('id') == identifier for entry in events)
        return saw and not already

    row = {'type': kind, 'at': math.floor(now * 1000) / 1000, 'pid': pid, 'pane': pane, 'id': identifier}
    if session:
        row['session'] = session
    _append_event(row, now=now, check=eligible)


def measure(days=14, now=None):
    """Evaluate shared Keep lessons and verified wins without scanning transcripts."""
    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError('Choose 1 to 365 days.')
    now = time.time() if now is None else now
    since = now - days * DAY
    prev_since = since - days * DAY
    lesson_data, win_data = all_entries(), all_wins()
    lesson_rows, win_rows = lesson_data['lessons'], win_data['wins']

    global_keeps = [row for row in lesson_rows
                    if row['project'] is None and row['kind'] == 'keep' and row['status'] == 'confirmed']
    pending_keeps = [row for row in lesson_rows
                     if row['project'] is not None and row['kind'] == 'keep'
                     and row['status'] == 'confirmed' and row['proposed_global'] and not disputed(row)]
    approved_wins = [row for row in win_rows if row['project'] is None]
    pending_wins = [row for row in win_rows if row['project'] is not None and row['proposed_global'] and not disputed(row)]
    active_global_keeps = [row for row in global_keeps if not disputed(row)]
    active_global_wins = [row for row in approved_wins if not disputed(row)]
    disputed_shared = sum(disputed(row) for row in global_keeps) + sum(disputed(row) for row in approved_wins)
    total_shared = len(active_global_keeps) + len(active_global_wins) + disputed_shared

    def bucket(start, end, *, end_inclusive=False):
        def in_window(ts):
            return start <= ts <= end if end_inclusive else start <= ts < end

        avoid = sum(row['kind'] == 'avoid' and in_window(row['created']) for row in lesson_rows)
        keep = sum(row['kind'] == 'keep' and in_window(row['created']) for row in lesson_rows)
        win_count = sum(in_window(row['created']) for row in win_rows)
        total = avoid + keep + win_count
        return {'avoid': avoid, 'keep': keep, 'wins': win_count,
                'keep_or_win_pct': round(100.0 * (keep + win_count) / total, 1) if total else None}

    events = _parse_events(exposure_path(), since, now)
    exp = [row for row in events if row.get('type', 'exposure') == 'exposure']
    reuses = sum(row.get('type') == 'reuse' for row in events)
    attributed_disputes = sum(row.get('type') == 'dispute' for row in events)
    by_id = {}
    for row in exp:
        for item_id in row['ids']:
            by_id[item_id] = by_id.get(item_id, 0) + 1
    return {
        'days': days,
        'enabled': enabled(),
        'pool': {
            'global_keep': len(active_global_keeps),
            'global_wins': len(active_global_wins),
            'pending_proposed_keep': len(pending_keeps),
            'pending_wins': len(pending_wins),
            'disputed_shared': disputed_shared,
            'dispute_rate': round(disputed_shared / total_shared, 3) if total_shared else None,
        },
        'balance': {
            'recent': bucket(since, now, end_inclusive=True),
            'previous': bucket(prev_since, since),
            'all_time': bucket(0, now, end_inclusive=True),
        },
        'exposures': {
            'count': len(exp),
            'projects_reached': len({row['pid'] for row in exp}),
            'avg_chars': round(sum(row['chars'] for row in exp) / len(exp), 1) if exp else 0.0,
            'reuses': reuses,
            'disputes': attributed_disputes,
            'by_id': dict(sorted(by_id.items(), key=lambda pair: (-pair[1], pair[0]))),
        },
        'decision_rule': (
            'After 14 days and >= 50 exposures: keep or grow only if dispute_rate < 0.10 and '
            'exposures.reuses, keep_or_win_pct, or a 10-tab spot check shows real reuse; '
            'drop or narrow if dispute_rate >= 0.20 or reuse is zero.'
        ),
        'skipped': {'lessons': lesson_data['skipped'], 'wins': win_data['skipped']},
    }


if __name__ == '__main__':
    import argparse
    import sys

    parser = argparse.ArgumentParser(description='Inspect lessons and shared-win metrics.')
    sub = parser.add_subparsers(dest='action', required=True)
    stats = sub.add_parser('stats')
    stats.add_argument('--days', type=int, default=14)
    parsed = parser.parse_args()
    try:
        print(json.dumps(measure(days=parsed.days), indent=2))
    except ValueError as exc:
        print(json.dumps({'error': str(exc)}))
        sys.exit(2)
