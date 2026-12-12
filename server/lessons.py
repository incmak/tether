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
                or not isinstance(row['disputes'], list) or len(row['disputes']) > 20
                or row['reviewed_at'] is not None and not _timestamp(row['reviewed_at'])):
            raise ValueError('The lesson file is invalid.')
        panes = set()
        for item in row['disputes']:
            if (not isinstance(item, dict) or set(item) != {'pane', 'reason', 'at'}
                    or not _pane(item.get('pane')) or item['pane'] in panes
                    or not isinstance(item.get('reason'), str) or len(item['reason']) > 200
                    or not _timestamp(item.get('at'))):
                raise ValueError('The lesson file is invalid.')
            panes.add(item['pane'])
    return rows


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


def reinforce(pid, identifier, pane=''):
    if not _pane(pane, empty=True):
        raise ValueError('Choose a writing pane.')
    def change(row):
        now = time.time()
        row.update(hits=row['hits'] + 1, last_hit=now)
        if (pane and row['first_pane'] and pane != row['first_pane']) or now - row['created'] >= DAY:
            row['status'] = 'confirmed'
    return _change(path(pid), identifier, change)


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


def dispute(pid, identifier, pane, reason):
    if not _pane(pane):
        raise ValueError('Choose a writing pane.')
    reason = _text(reason, 200)
    def change(row):
        if any(item['pane'] == pane for item in row['disputes']):
            raise ValueError('This tab already disputed this lesson.')
        if len(row['disputes']) >= 20:
            raise ValueError('This lesson has 20 disputes. Review it in Tether first.')
        row['disputes'].append({'pane': pane, 'reason': reason, 'at': time.time()})

    def saved(row, target):
        _audit_lesson('lesson.dispute', 'Disputed', pid if target == file else None, row)

    file = path(pid)
    return _change(file, identifier, change, fallback=global_path(), after_save=saved)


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
