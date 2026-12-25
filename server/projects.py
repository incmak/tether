"""Session projects: context that agents in a tmux session get when they start.

Each tmux session has the session option @project (a random id). The id names a bundle folder,
paths.TETHER/projects/<id>/:
  project.json      name, revision (+1 on each change the person makes), budget, seen, archived_from
  INSTRUCTIONS.md   what the person wrote
  files/            pinned copies; links.json holds pins that point at files that exist elsewhere
  notes/            agent notes that the person reviews; a deleted note goes to notes/.trash/
render() builds the text an agent gets at start, resume, clear and compact. Built-in guidance has its own
allowance. The project budget covers the remaining content, and the whole prompt has a hard cap.
Rename, cd, split and close do not change the id. A bundle folder exists only after the first write."""
import errno
import file_lock
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from pathlib import Path

import files
import optimizations
import outcomes
import paths


ID = re.compile(r'[0-9a-f]{12}')
NOTE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._ -]{0,79}\.md')
BUDGET = 4000
BUDGET_MIN, BUDGET_MAX = 1000, 10000  # 10,000 is the limit of a Claude Code hook's output
INSTRUCTIONS_LIMIT = 20000
NOTE_LIMIT = 100000
NOTE_BYTES = 4 * NOTE_LIMIT  # max UTF-8 bytes in an editable note
COPY_LIMIT = 1024 * 1024
PINS_LIMIT = 50
NEWEST = 5
EXCERPT = 600
SETTINGS_JOURNAL = '.settings-undo.json'
SETTINGS_PREVIOUS = '.settings-previous'
SETTINGS_NEXT = '.settings-next'


class ProjectError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class _InvalidSettingsJournal(Exception):
    pass


def invalid(message):
    return ProjectError(400, message)


def root():
    return paths.TETHER / 'projects'


def bundle(pid):
    if not isinstance(pid, str) or not ID.fullmatch(pid):
        raise invalid('Choose a project.')
    return root() / pid


# ---- the session option ----

def session_project(session_id, run=subprocess.run, *, create=True):
    """The @project id of a tmux session ($N). Assign one when missing if create is true."""
    if not isinstance(session_id, str) or not re.fullmatch(r'\$[0-9]+', session_id):
        raise invalid('Choose a session.')
    shown = run([paths.TMUX, 'display-message', '-p', '-t', session_id + ':', '#{session_id}\t#{session_name}\t#{@project}'],
                capture_output=True, text=True, timeout=5)
    fields = shown.stdout.rstrip('\n').split('\t')
    if shown.returncode or len(fields) != 3 or fields[0] != session_id:
        raise ProjectError(404, 'That session is gone. Refresh the list and try again.')
    pid = fields[2]
    if not ID.fullmatch(pid):
        if not create:
            return None, fields[1]
        pid = secrets.token_hex(6)
        set_ = run([paths.TMUX, 'set-option', '-t', session_id, '@project', pid], capture_output=True, text=True, timeout=5)
        if set_.returncode:
            raise ProjectError(500, set_.stderr.strip() or 'Could not give the session a project.')
        import browser_cdp
        browser_cdp.sync_session(session_id, run=run, mark=True)
    return pid, fields[1]


# ---- files on disk ----

def _sync_directory(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _write(path, text, *, durable=False, before_replace=None, create=False):
    """Publish exact UTF-8 bytes atomically and return the published file's stat."""
    if before_replace is None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.tmp')
    try:
        with open(temp, 'x', encoding='utf-8', newline='') as out:
            out.write(text)
            out.flush()
            if durable:
                os.fsync(out.fileno())
            if create:
                os.link(temp, path)  # Refuse to replace any existing name.
                temp.unlink()
            else:
                if before_replace is not None:
                    before_replace()
                os.replace(temp, path)
            if durable:
                _sync_directory(path.parent)
            return os.fstat(out.fileno())
    finally:
        temp.unlink(missing_ok=True)


def _read(path, limit=None):
    try:
        with open(path, encoding='utf-8', errors='replace') as source:
            return source.read(limit) if limit else source.read()
    except FileNotFoundError:
        return ''


def meta(pid):
    data = {}
    try:
        data = json.loads(_read(bundle(pid) / 'project.json') or '{}')
    except ValueError:
        pass
    data = data if isinstance(data, dict) else {}
    budget = data.get('budget')
    return {'name': data.get('name') if isinstance(data.get('name'), str) else '',
            'revision': data.get('revision') if isinstance(data.get('revision'), int) else 0,
            'budget': budget if isinstance(budget, int) and BUDGET_MIN <= budget <= BUDGET_MAX else BUDGET,
            'seen': data.get('seen') if isinstance(data.get('seen'), (int, float)) else 0,
            'archived_from': data.get('archived_from') if isinstance(data.get('archived_from'), list) else []}


def audit_name(pid):
    """Use the saved project name when the audit log can read it."""
    try:
        return meta(pid)['name'] or None
    except Exception:  # Optional audit metadata must not affect the change being recorded.
        return None


def _save_meta(pid, data):
    _write(bundle(pid) / 'project.json', json.dumps(data, indent=2) + '\n')


def _next_meta(data, revision, archive_name=None, **fields):
    """Check the base revision while the caller holds the bundle lock."""
    if revision is not None and revision != data['revision']:
        raise ProjectError(409, 'The project changed in another tab. Reload it and try again.')
    if archive_name:
        fields['name'] = archive_name
    return dict(data, **fields, revision=data['revision'] + 1)


def _file_id(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _clear_settings_journal(folder):
    # Remove the intent first. Without it, neither scratch file is needed for recovery.
    (folder / SETTINGS_JOURNAL).unlink(missing_ok=True)
    (folder / SETTINGS_PREVIOUS).unlink(missing_ok=True)
    (folder / SETTINGS_NEXT).unlink(missing_ok=True)


def _read_settings_journal(folder):
    journal = folder / SETTINGS_JOURNAL
    try:
        # Some special files cannot be opened even with O_NONBLOCK.
        if not stat.S_ISREG(journal.lstat().st_mode):
            raise _InvalidSettingsJournal('Journal is not a regular file')
        fd = os.open(journal, files.READ_FLAGS)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            raise _InvalidSettingsJournal('Journal is not a regular file') from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _InvalidSettingsJournal('Journal is not a regular file')
        with os.fdopen(fd, 'rb', closefd=False) as source:
            raw = source.read(4097)
    finally:
        os.close(fd)
    if len(raw) > 4096:
        raise _InvalidSettingsJournal('Project settings journal is too large')
    try:
        change = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise _InvalidSettingsJournal('Invalid project settings journal') from exc
    if not isinstance(change, dict):
        raise _InvalidSettingsJournal('Invalid project settings journal')
    return change


def _quarantine_settings_journal(folder, reason):
    quarantine = folder / '.settings-quarantine'
    quarantine.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(quarantine.lstat().st_mode):
        raise NotADirectoryError(errno.ENOTDIR, 'Invalid settings quarantine directory', quarantine)
    entry = quarantine / str(time.time_ns())
    entry.mkdir(mode=0o700)
    moved = []
    try:
        # Keep the journal available for a retry until the scratch files have moved.
        for name in (SETTINGS_PREVIOUS, SETTINGS_NEXT, SETTINGS_JOURNAL):
            if _file_id(folder / name) is not None:
                os.replace(folder / name, entry / name)
                moved.append(name)
    except OSError:
        for name in reversed(moved):
            with suppress(OSError):
                os.replace(entry / name, folder / name)
        with suppress(OSError):
            entry.rmdir()
        raise

    print(f'tether: project {folder.name}: quarantined an unreadable settings recovery record '
          f'({reason}) in {entry}', file=sys.stderr)
    with suppress(OSError):
        entries = sorted((path for path in quarantine.iterdir()
                          if path.name.isdecimal() and not path.is_symlink() and path.is_dir()),
                         key=lambda path: int(path.name), reverse=True)
        for old in entries[3:]:
            shutil.rmtree(old, ignore_errors=True)


def _recover_settings(folder, revision, *, writing):
    """Resolve an interrupted side-file update using project.json as the commit record."""
    try:
        change = _read_settings_journal(folder)
        if change is None:
            return
        path = change.get('path')
        try:
            valid_path = isinstance(path, str) and b'\0' not in os.fsencode(path)
        except UnicodeError:
            valid_path = False
        if not valid_path:
            raise _InvalidSettingsJournal('Invalid project settings journal path')
        parts = Path(path).parts
        if parts not in (('INSTRUCTIONS.md',), ('links.json',)) and not (
            len(parts) == 2 and parts[0] == 'files' and parts[1] != '..'
        ):
            raise _InvalidSettingsJournal('Invalid project settings journal path')
        base = change.get('revision')
        if not isinstance(base, int) or revision not in (base, base + 1) or not {'previous', 'next'} <= change.keys():
            raise _InvalidSettingsJournal('Invalid project settings journal revision')

        target = folder.joinpath(*parts)
        if revision == base and _file_id(target) == change['next']:
            # Only undo this transaction's publication. If it never landed or a different
            # file now occupies the name, leave that file alone.
            if change['previous'] is None:
                target.unlink(missing_ok=True)
            else:
                previous = folder / SETTINGS_PREVIOUS
                if _file_id(previous) != change['previous']:
                    raise _InvalidSettingsJournal('Missing project settings backup')
                os.replace(previous, target)
    except _InvalidSettingsJournal as exc:
        try:
            _quarantine_settings_journal(folder, str(exc))
        except OSError:
            if writing:
                raise
        return
    try:
        _clear_settings_journal(folder)
    except OSError:
        if writing:
            raise  # Another write must wait until this intent is resolved and removed.


@contextmanager
def _settings_lock(pid, *, writing=True):
    folder, lock = _settings_location(pid)
    with _bundle_file_lock(lock):
        if _physical_bundle(pid) != folder:
            raise ProjectError(409, 'The project folder moved. Reload it and try again.')
        data = meta(pid)
        _recover_settings(folder, data['revision'], writing=writing)
        yield data


def _lock_exists(lock):
    """A writer has taken this bundle lock: the writer lock (B605) or the file that earlier versions locked."""
    return file_lock.writer_path(lock).exists() or lock.exists()


def _physical_bundle(pid):
    return Path(os.path.realpath(bundle(pid)))


def _settings_location(pid):
    folder = _physical_bundle(pid)
    if folder.parent == Path(os.path.realpath(root())) and ID.fullmatch(folder.name):
        return folder, _note_lock_path(folder.name)
    # Settings reached through two links still need the same lock. Upkeep
    # keeps its established per-ID lock and refuses writes to linked notes.
    key = hashlib.sha256(os.fsencode(folder)).hexdigest()
    return folder, root() / '.note-locks' / f'settings-{key}'


def _read_settings(pid, snapshot):
    folder, lock = _settings_location(pid)
    if not _lock_exists(lock):
        # A legacy or empty bundle has no lock. If a first writer appears during
        # the read, discard that snapshot and read again under its lock.
        result = snapshot(meta(pid))
        if not _lock_exists(lock) and _physical_bundle(pid) == folder:
            return result
    with _settings_lock(pid, writing=False) as data:
        return snapshot(data)


def _save_settings_file(pid, updated, target, body, *, create=False):
    """Publish one side file and then its revision while the bundle lock is held."""
    folder = bundle(pid)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _clear_settings_journal(folder)  # Scratch files can survive a process exit before the intent.
    previous, staged = folder / SETTINGS_PREVIOUS, folder / SETTINGS_NEXT
    before = _file_id(target)
    if create and before is not None:
        raise FileExistsError(errno.EEXIST, 'The pin name is already in use', target)
    try:
        if before is not None:
            os.link(target, previous, follow_symlinks=False)
        if body is not None:
            with staged.open('xb') as out:
                out.write(body)
        change = {'revision': updated['revision'] - 1, 'path': str(target.relative_to(folder)),
                  'previous': before, 'next': _file_id(staged)}
        _write(folder / SETTINGS_JOURNAL, json.dumps(change) + '\n', durable=True)
        if _file_id(target) != before:
            raise ProjectError(409, 'The project file changed. Reload it and try again.')
        if body is None:
            target.unlink()
        elif create:
            os.link(staged, target)  # Keep the copy invisible until it is complete.
        else:
            os.replace(staged, target)
        _save_meta(pid, updated)
    except (OSError, ProjectError):
        revision = meta(pid)['revision']
        if revision != updated['revision']:
            _recover_settings(folder, revision, writing=True)
            _clear_settings_journal(folder)
            raise
    with suppress(OSError):
        _clear_settings_journal(folder)  # The revision is committed, even if cleanup must wait.
    return updated


def set_name(pid, name):
    """Keep the name the bundle shows in an archive. Not a revision: agents do not see it."""
    if isinstance(name, str) and name and bundle(pid).exists():
        with _settings_lock(pid, writing=False) as data:
            if data['name'] != name and bundle(pid).exists():
                _recover_settings(bundle(pid), data['revision'], writing=True)
                data['name'] = name
                _save_meta(pid, data)


def instructions(pid):
    return _read_settings(pid, lambda _: _read(bundle(pid) / 'INSTRUCTIONS.md'))


def set_instructions(pid, text, revision, *, archive_name=None):
    if not isinstance(text, str) or len(text) > INSTRUCTIONS_LIMIT:
        raise invalid(f'Instructions can have at most {INSTRUCTIONS_LIMIT:,} characters.')
    if not isinstance(revision, int):
        raise invalid('Reload the project and try again.')
    text = text.strip()
    body = (text + '\n' if text else '').encode('utf-8')
    with _settings_lock(pid) as data:
        updated = _next_meta(data, revision, archive_name)
        return _save_settings_file(pid, updated, bundle(pid) / 'INSTRUCTIONS.md', body)


def set_budget(pid, chars, revision, *, archive_name=None):
    if not isinstance(chars, int) or not BUDGET_MIN <= chars <= BUDGET_MAX:
        raise invalid(f'Choose a size from {BUDGET_MIN:,} to {BUDGET_MAX:,} characters.')
    with _settings_lock(pid) as data:
        updated = _next_meta(data, revision, archive_name, budget=chars)
        _save_meta(pid, updated)
        return updated


# ---- pinned files ----

def _links(pid):
    try:
        data = json.loads(_read(bundle(pid) / 'links.json') or '[]')
    except ValueError:
        return []
    return [item for item in data if isinstance(item, dict) and isinstance(item.get('name'), str) and isinstance(item.get('path'), str)] if isinstance(data, list) else []


def pins(pid, home=None):
    """Every pin: copies in files/ first, then links. A link to a file that is gone says so."""
    return _read_settings(pid, lambda _: _pins(pid, home))


def _pins(pid, home):
    home = files.files_root(home)
    folder = bundle(pid) / 'files'
    found = []
    if folder.is_dir():
        for entry in sorted(folder.iterdir()):
            if entry.is_file() and not entry.is_symlink() and not entry.name.startswith('.'):
                found.append({'name': entry.name, 'kind': 'copy', 'path': str(entry), 'size': entry.stat().st_size, 'missing': False})
    for link in _links(pid):
        real = Path(link['path'])
        found.append({'name': link['name'], 'kind': 'link', 'path': files.shown(real, home) if files.inside(real, home) else str(real),
                      'size': real.stat().st_size if real.is_file() else None, 'missing': not real.is_file()})
    return found


def pin(pid, path_text, mode, revision, home=None, *, archive_name=None):
    """Pin a file from the Files explorer: a link to it, or a copy (at most 1 MB). Secret files are refused."""
    if mode not in ('link', 'copy'):
        raise invalid('Choose link or copy.')
    home = files.files_root(home)
    try:
        _, real, is_dir, _ = files.locate(path_text, home)
    except files.FilesError as exc:
        raise ProjectError(exc.status, str(exc)) from exc
    if is_dir:
        raise invalid('Pin a file, not a folder.')
    with _settings_lock(pid) as data:
        updated = _next_meta(data, revision, archive_name)
        current = _pins(pid, home)
        if len(current) >= PINS_LIMIT:
            raise invalid(f'A project can pin at most {PINS_LIMIT} files.')
        names = {item['name'] for item in current}
        name = real.name
        stem, dot, suffix = name.partition('.')
        count = 2
        while name in names:
            name = f'{stem} {count}{dot}{suffix}'
            count += 1
        if mode == 'link':
            if any(item['kind'] == 'link' and item['path'] == files.shown(real, home) for item in current):
                raise invalid('That file is pinned already.')
            links = _links(pid) + [{'name': name, 'path': str(real)}]
            body = (json.dumps(links, indent=2) + '\n').encode('utf-8')
            return _save_settings_file(pid, updated, bundle(pid) / 'links.json', body)
        fd = files.open_read(home, real)
        with os.fdopen(fd, 'rb') as source:
            body = source.read(COPY_LIMIT + 1)
        if len(body) > COPY_LIMIT:
            raise invalid('A copy can be at most 1 MB. Pin a link instead.')
        return _save_settings_file(pid, updated, bundle(pid) / 'files' / name, body, create=True)


def unpin(pid, name, revision, *, archive_name=None):
    if not isinstance(name, str) or not name or '/' in name or name.startswith('.'):
        raise invalid('Choose a pinned file.')
    with _settings_lock(pid) as data:
        updated = _next_meta(data, revision, archive_name)
        links = _links(pid)
        kept = [item for item in links if item['name'] != name]
        copy = bundle(pid) / 'files' / name
        if len(kept) == len(links) and not copy.is_file():
            raise ProjectError(404, 'That pin is gone.')
        if len(kept) != len(links):
            body = (json.dumps(kept, indent=2) + '\n').encode('utf-8')
            return _save_settings_file(pid, updated, bundle(pid) / 'links.json', body)
        return _save_settings_file(pid, updated, copy, None)


# ---- notes ----

def _title(text, name):
    """A note's title: the frontmatter name or description, else the first heading, else the file name."""
    lines = text.splitlines()
    if lines[:1] == ['---']:
        for line in lines[1:20]:
            if line == '---':
                break
            key, _, value = line.partition(':')
            if key.strip() in ('description', 'name') and value.strip():
                return value.strip()[:120]
    for line in lines[:30]:
        if line.startswith('#'):
            return line.lstrip('#').strip()[:120] or name
    return name


def _linked_note_folder(path):
    folder = path.parent
    return folder.parent.is_symlink() or folder.is_symlink()


def _note(pid, name):
    if not isinstance(name, str) or not NOTE.fullmatch(name):
        raise invalid('Use a note name that ends in .md, with letters, digits, space, dot, dash or underscore.')
    return bundle(pid) / 'notes' / name


def _require_writable_note_folder(path):
    if _linked_note_folder(path):
        raise invalid('The notes folder is a link. Open the file in its original folder.')


def notes(pid, *, repository=None):
    """Every note, newest first. A note is new when it changed after the person last looked."""
    folder = bundle(pid) / 'notes'
    seen = meta(pid)['seen']
    found = []
    if folder.is_dir():
        for entry in folder.iterdir():
            if NOTE.fullmatch(entry.name) and entry.is_file() and not entry.is_symlink():
                st = entry.stat()
                header = _read(entry, 4096)
                found.append({'name': entry.name, 'title': _title(header, entry.name), 'size': st.st_size,
                              'mtime': int(st.st_mtime * 1000), 'new': st.st_mtime > seen})
                if repository:
                    # Scope only prompt excerpts. The notes API and preview still show every note.
                    title, _, rest = header.partition('\n')
                    tag = rest.lstrip().partition('\n')[0].strip()
                    found[-1]['excerpt'] = title.startswith('# ') and tag in ('Repository: ' + repository, 'Repository: *')
    return sorted(found, key=lambda item: -item['mtime'])


def has_notes(pid):
    """Whether notes(pid) would list anything, without reading a note. Every sidebar poll asks (B1735)."""
    folder = bundle(pid) / 'notes'
    return folder.is_dir() and any(NOTE.fullmatch(entry.name) and entry.is_file() and not entry.is_symlink()
                                   for entry in folder.iterdir())


def _note_lock_path(pid):
    return bundle(pid).parent / '.note-locks' / pid


@contextmanager
def note_write_lock(pid):
    """Lock the bundle, including note changes by Upkeep. The lock stays put when a bundle moves."""
    with _bundle_file_lock(_note_lock_path(pid)):
        yield


@contextmanager
def _bundle_file_lock(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(path):
        yield


def _note_identity(info):
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


def _note_revision(path, info, data):
    stamp = repr(_note_identity(info)).encode('ascii')
    return hashlib.sha256(os.fsencode(path) + b'\0' + stamp + b'\0' + data).hexdigest()


def _note_conflict():
    return ProjectError(409, 'The note changed or was deleted. Reopen it to check the latest version.')


def _note_snapshot(path):
    """Read one version of a regular file with an upper bound on the bytes we load."""
    try:
        fd = os.open(path, files.READ_FLAGS)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ELOOP):
            raise ProjectError(404, 'That note is gone.') from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ProjectError(404, 'That note is gone.')
        with os.fdopen(fd, 'rb', closefd=False) as source:
            data = source.read(NOTE_BYTES + 1)
        if _note_identity(info) != _note_identity(os.fstat(fd)):
            raise _note_conflict()
        return info, data
    finally:
        os.close(fd)


def _note_text(data):
    # Keep universal newlines, as in _read. A lossy UTF-8 decode is for a read-only preview.
    reason = None
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        text = data.decode('utf-8', errors='replace')
        reason = 'This note contains bytes outside UTF-8.'
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    if len(data) > NOTE_BYTES or len(text) > NOTE_LIMIT:
        reason = f'This note is longer than {NOTE_LIMIT:,} characters.'
    return text[:NOTE_LIMIT], reason


def read_note(pid, name):
    path = _note(pid, name)
    info, data = _note_snapshot(path)
    text, reason = _note_text(data)
    if not reason and _linked_note_folder(path):
        reason = 'This note is in a linked folder.'
    if reason:
        return {'name': name, 'text': text, 'revision': None, 'read_only': reason}
    return {'name': name, 'text': text, 'revision': _note_revision(path, info, data)}


def _require_note_revision(path, revision):
    try:
        info, data = _note_snapshot(path)
    except ProjectError as exc:
        if exc.status == 404:
            raise _note_conflict() from None
        raise
    if _note_revision(path, info, data) != revision or _note_text(data)[1]:
        raise _note_conflict()
    return info


def _check_note_identity(path, before):
    # Agents can also write directly. Check for changes once more after staging the write.
    try:
        current = path.lstat()
    except FileNotFoundError:
        raise _note_conflict() from None
    if _note_identity(current) != _note_identity(before):
        raise _note_conflict()


def write_note(pid, name, text, revision=None):
    """Create a new note, or replace exactly the revision the editor opened."""
    if not isinstance(text, str) or len(text) > NOTE_LIMIT:
        raise invalid(f'A note can have at most {NOTE_LIMIT:,} characters.')
    path = _note(pid, name)
    data = text.encode('utf-8')
    with note_write_lock(pid):
        _require_writable_note_folder(path)
        if revision is None:
            try:
                _write(path, text, create=True)
            except FileExistsError:
                raise _note_conflict() from None
            return {'name': name}
        before = _require_note_revision(path, revision)
        after = _write(path, text, before_replace=lambda: _check_note_identity(path, before))
        return {'name': name, 'revision': _note_revision(path, after, data)}


def trash_name(name):
    return f'{time.strftime("%Y%m%d-%H%M%S")}-{secrets.token_hex(8)}-{name}'


def delete_note(pid, name, revision):
    """Move the opened revision to notes/.trash/."""
    path = _note(pid, name)
    with note_write_lock(pid):
        _require_writable_note_folder(path)
        before = _require_note_revision(path, revision)
        trash = path.parent / '.trash'
        if trash.is_symlink():
            raise invalid('The notes trash folder is a link. Tether cannot move the note there.')
        trash.mkdir(mode=0o700, exist_ok=True)
        kept = trash_name(name)
        if os.path.lexists(trash / kept):
            raise ProjectError(409, 'That name is in the notes trash already. Try again.')
        _check_note_identity(path, before)
        os.replace(path, trash / kept)
        return {'name': name, 'trash': kept}


def mark_seen(pid, *, archive_name=None):
    if bundle(pid).exists():
        with _settings_lock(pid) as data:
            if bundle(pid).exists():
                data['seen'] = time.time()
                if archive_name:
                    data['name'] = archive_name
                _save_meta(pid, data)


# ---- what an agent gets ----

def _fit(parts, budget):
    """Fit (priority, text) parts by ascending priority and keep their original reading order.

    Priorities are (tier, sort key), with negative mtime as the sort key for excerpts.
    Ties fit in input order. Cut the first overflow at a line end and omit the rest.
    Returns one string per part, in the input order ('' for a part left out).
    """
    out = [''] * len(parts)
    for index in sorted(range(len(parts)), key=lambda index: parts[index][0]):
        _, part = parts[index]
        if len(part) <= budget:
            out[index] = part
            budget -= len(part)
            continue
        note = '\n[Cut to fit the project size limit. The full text is in the project folder.]\n'
        room = budget - len(note)
        if room > 200:
            out[index] = part[:room].rpartition('\n')[0] + note
        elif budget >= len(note):
            # Too little room for the body. Keep the part's heading line when it fits, so the agent knows what was cut.
            end = part.find('\n', 1) + 1
            heading = part[:end] if part.startswith('\n#') and end and end + len(note) <= budget else ''
            out[index] = heading + note
        break
    return out


def _note_parts(pid, level, repository=None):
    """A notes block in reading order, with its heading attached to the first part."""
    found = notes(pid, repository=repository)
    selected = [item for item in found if item.get('excerpt', True)][:NEWEST]
    folder = bundle(pid) / 'notes'
    heading = f'\n### {level} notes\n'
    parts = []
    for item in selected:
        body = _read(folder / item['name'], EXCERPT + 1).strip()
        excerpt = f'\n#### {item["name"]}\n{body[:EXCERPT]}{" …" if len(body) > EXCERPT else ""}\n'
        parts.append(((4, -item['mtime']), heading + excerpt))
        heading = ''
    if older := [item for item in found if item not in selected]:
        lines = ''.join(f'- {item["name"]}: {item["title"]}\n' for item in older)
        parts.append(((5, 0), heading + ('\nOther notes:\n' if repository else '\nOlder notes:\n') + lines))
    return parts


def _shared_parts(pid):
    """Small capped block of confirmed Keep lessons and verified wins from other projects."""
    import lessons  # lessons imports this module
    try:
        section, items = lessons.format_shared(pid)
    except (OSError, ValueError):
        return [], []
    return ([((3, 1), section)], items) if section else ([], [])


def _group_parts(group, home):
    """A stack's identity and guidance, its separate notes block in reading order, and its rendered revision."""
    gpid, name = group['pid'], group['name']
    gdata, instructions_text, pinned = _settings_snapshot(gpid, home)
    text = instructions_text.strip()
    folder = bundle(gpid)
    parts = [((1, 0), f'\n## Stack: {name}\nThis tab is in the stack "{name}" of this tmux session. '
              + ('The user wrote this guidance for agents in the stack. Follow it.\n' if text or pinned else '\n')
              + f'Stack folder: {folder}\n'
              + f'Save a fact that only this stack needs as a Markdown note in {folder}/notes/ (same rules as project notes). '
              'Facts for the whole session go in the project notes folder.\n')]
    if text:
        parts.append(((2, 0), f'\n### Stack instructions\n{text}\n'))
    if pinned:
        lines = '\n'.join(f'- {item["name"]}: {item["path"]}{" (gone)" if item["missing"] else ""}' for item in pinned)
        parts.append(((2, 0), f'\n### Stack pinned files\nRead a file when the task needs it.\n{lines}\n'))
    if stack_outcomes := outcomes.render_section(gpid, heading='### Stack outcomes'):
        parts.append(((2, 0), stack_outcomes))
    return parts, _note_parts(gpid, 'Stack'), gdata['revision']


def _settings_snapshot(pid, home):
    return _read_settings(pid, lambda data: (data, _read(bundle(pid) / 'INSTRUCTIONS.md'), _pins(pid, home)))


def render_with_revision(pid, agent='claude', home=None, group=None, backlog_project=None, *,
                         include_shared=True, record_shared=False, session='', pane='', on_shared=None):
    """Return (rendered prompt, '@project_rev' mark captured from the exact rendered snapshot(s))."""
    settings = _settings_snapshot(pid, home)
    group_rev = [None]
    prompt, _ = _render(pid, settings, home, group, backlog_project, group_rev=group_rev,
                        agent=agent, include_shared=include_shared, record_shared=record_shared,
                        session=session, pane=pane, on_shared=on_shared)
    mark = f'{pid}:{settings[0]["revision"]}'
    if group and group_rev[0] is not None:
        mark += f'+{group["pid"]}:{group_rev[0]}'
    return prompt, mark


def render(pid, agent='claude', home=None, group=None, backlog_project=None, *,
           include_shared=True, record_shared=False, session='', pane='', on_shared=None):
    """The text an agent gets. Reading never makes the bundle folder.
    group: {'pid', 'name'} for a tab in a group (groups.py). Stack notes follow the project notes.
    Tether's rules are always whole. The budget goes to the rest by priority: the project name and stack identity,
    then user instructions and pins, then the open backlog, then shared wins and Keep lessons from other projects,
    then the newest excerpts across project and stack, then other note titles. With a repository, excerpt only
    matching and explicitly shared project notes. Output keeps its reading order.
    backlog_project: the agent's repository name (backlog.project_name). With it, the open backlog items for the inbox
    and that project are listed. The project preview has no tab, so it passes none."""
    prompt, _ = _render(pid, _settings_snapshot(pid, home), home, group, backlog_project,
                        agent=agent, include_shared=include_shared, record_shared=record_shared,
                        session=session, pane=pane, on_shared=on_shared)
    return prompt


def _render(pid, settings, home, group=None, backlog_project=None, *, group_rev=None,
            agent='claude', include_shared=True, record_shared=False, session='', pane='', on_shared=None):
    """Build the prompt and count the characters that do not use the project budget."""
    data, instructions_text, pinned = settings
    text = instructions_text.strip()
    folder = bundle(pid)
    heading = '# Tether project'
    intro = (('\nProject guidance from Tether. The user wrote it for every agent in this tmux session. Follow it.\n'
              if text or pinned else '\nAgents in this tmux session share this project folder.\n')
             + f'Project folder: {folder}\n'
             + f'\n## Notes\nSave a project fact that other agents in this session need as a Markdown file in {folder}/notes/ '
             '(one topic per file, a "# Title" first line). Keep your own memory as before. The user reviews notes in Tether.\n')
    intro += ('After the title, copy the tab’s Repository line if present (blank lines allowed). Use "Repository: *" for all repos. '
              'Other notes appear by title in repository tabs. Read relevant notes from the folder.\n')
    content = [((1, 0), ': ' + data['name'] if data['name'] else '')]
    if backlog_project:
        content.append(((3, 0), f'Repository: {backlog_project}\n'))
    if text:
        content.append(((2, 0), f'\n## Instructions\n{text}\n'))
    if pinned:
        lines = '\n'.join(f'- {item["name"]}: {item["path"]}{" (gone)" if item["missing"] else ""}' for item in pinned)
        content.append(((2, 0), f'\n## Pinned files\nRead a file when the task needs it.\n{lines}\n'))
    if project_outcomes := outcomes.render_section(pid, heading='## Standing outcomes'):
        content.append(((2, 0), project_outcomes))
    stack_notes = []
    if group:
        group_parts, stack_notes, grev = _group_parts(group, home)
        if group_rev is not None:
            group_rev[0] = grev
        content.extend(group_parts)
    fixed = ['\n## Tab icon\nOnce the task is clear, run `tmux set-option -p -t "$TMUX_PANE" @chat_icon NAME`. NAME: a lucide.dev '
             f'icon name, or svg-X after you write a 24x24 stroke SVG to {paths.TETHER}/icons/X.svg. Skip it if @chat_icon_by is "user" or "tether".\n']
    tab_cli = paths.agent_cli('agent_tab_cli.py')
    how_to_work = [
        *(optimizations.SIMPLE_AND_RIGHT_LINES if optimizations.enabled(optimizations.SIMPLE_AND_RIGHT) else ()),
        *(optimizations.AMBITION_LINES if optimizations.enabled(optimizations.AMBITION) else ()),
    ]
    if how_to_work:
        fixed.append('\n## How to work\n' + '\n'.join(how_to_work) + '\n')
    fixed.append('\n## Naming tabs\nWrite a tab\'s name in backticks exactly as tab command `name --pane %N` prints it, '
                 'not from memory, a title or a pane id. If none prints, describe the tab.\n')
    fixed.append('\n## Claims of absence\nRead the exact version’s source, official docs or config before you say something is absent, cannot work or has no fix. '
                 'A failed search for guessed names or a page that did not load is not evidence of absence. '
                 'If you skipped the primary source, add a "Not checked:" line that names it. Keep looking if the answer affects what the user does.\n')
    fixed.append('\n## Watchers\nFor messages, CI, logs over 30 min, run `tether watch add --name N --cmd \'SCRIPT\'` (see `--help`). '
                 'It wakes this tab only on events. Monitor: under 30 min. CronCreate: schedules only, never to poll.\n'
                 'Standing project/stack outcomes: `tether outcome --help` (list, show, add, attach, report).\n')
    fixed.append(f'\n## New tabs and reviewers\nDelegate only when authorized and useful. Assign scope and ownership. '
                 'Use `--worktree` for code, then `wait`. '
                 'Use tabs for reviews, advice and work the user steers.\n'
                 f'Start tabs, sessions and reviewers with `{tab_cli} start ...` instead of tmux. '
                 '`--review-it`: review each done commit. `--reviews-me`: let the new tab review you. '
                 'See `start --help` for ownership, stacks and worktrees. Use `--help` for review controls. '
                 'Start your review reply with APPROVED when nothing is wrong. '
                 '`send --pane %N "text"` (`-` = stdin) steers your helper. '
                 'Only Tether sends review requests to a reviewer tab. '
                 '`wait --pane %N` returns JSON. See `wait --help` for timeouts and exit codes. '
                 'Save work and findings in notes/. `close --pane %N` closes idle, crashed or verified first-run tabs; '
                 '`dismiss --pane %N` picks Back in Codex app sign-in. '
                 'When asked, run `close --self` (0 schedules close after your reply). '
                 'After verified work, if your reply ends Needs you: no, run `done --self`. '
                 'A new user prompt reopens the tab. Helpers and reviewers skip Done. '
                 f'Coordinate tabs: `{paths.agent_cli("agent_coordinator_cli.py")} claim`.\n')
    backlog = paths.agent_cli('agent_backlog_cli.py')
    fixed.append(f'\n## Backlog\nOne backlog serves all sessions. Change it only with `{backlog}`, never edit its file. '
                 'Commands: `list`, `add "title" --detail "why"`, `detail B12 "text"`, `start B12`, `done B12 "result"`, `move B12 PROJECT`, `needs B12 B3` (B12 waits until B3 is done). '
                 '`--project NAME` files elsewhere. `list`: the inbox and this project\'s open items. `show B12`: its details.\n'
                 '- Add an item, without asking, for real work outside your task over about 5 minutes. No style nits or steps of your task.\n'
                 '- Work on an item when the user asks, or when your autonomy level tells you to work the backlog. '
                 'Run `start` first. When finished, run `done` with the commit, PR, or outcome.\n'
                 '- An item that is not this tab\'s task goes to a new tab, at every autonomy level, also mid-work. '
                 'First `hand B12`; if refused, pick another. '
                 'Write a handoff note in the work-notes folder (goal, state, decisions, evidence, files, open PRs and branches, what not to redo). '
                 f'Run `{tab_cli} start --owner self --name "B12 two to four words" --cwd ITEM_REPO "TASK"` '
                 'as its own command, not after `cd` or `;`. '
                 'TASK gives the note path and says to run `start B12` first. '
                 'Report the new tab name. Hand off one item, then stop.\n')
    reminder = paths.agent_cli('agent_reminder_cli.py')
    tools = ('\n## Tether tools\n'
             'Use outside apps (Outlook, Microsoft To Do, calendars, cron or CronCreate) '
             'only if the user names them.\n'
             f'- Reminders ("remind me", "follow up on <day>"): `{reminder} add "text" --at "YYYY-MM-DD HH:MM"` (Tether time zone).\n'
             '- Times like `in 2h` and `tomorrow 10:00` also work. Use `list`, `done R3`, `snooze R3 --until "in 2h"`, or `--help` for repeats.\n'
             f'- A message, watch alert or review request did not reach a tab: `{paths.agent_cli("agent_send_log_cli.py")} --pane %N` shows why.\n'
             '- `tether tools` lists all Tether agent commands.\n')
    waiting = []
    if backlog_project is not None:
        import backlog as backlog_store  # backlog imports this module
        items, count = backlog_store.summary(backlog_project)
        if items:
            shown = ''.join(f'- {item}\n' for item in items)  # backlog.summary bounds each line
            more = f'{count - len(items)} more: run `list`.\n' if count > len(items) else ''
            waiting.append(((3, 0), f'\n### Open backlog items ({count})\n{shown}{more}'))
    shared, shared_items = _shared_parts(pid) if include_shared else ([], [])
    project_notes = _note_parts(pid, 'Project', backlog_project)
    rules = ''.join(fixed)
    fixed_chars = len(heading) + len(intro) + len(rules) + len(tools)
    limit = min(data['budget'], BUDGET_MAX - fixed_chars)
    fitted = _fit(content + waiting + shared + project_notes + stack_notes, limit)
    # Keep the project name on the heading line and the backlog list under its own heading.
    title = ''.join(fitted[:1])
    main_end = len(content)
    backlog_end = main_end + len(waiting)
    shared_end = backlog_end + len(shared)
    main = ''.join(fitted[1:main_end])
    open_items = ''.join(fitted[main_end:backlog_end])
    shared_text = ''.join(fitted[backlog_end:shared_end])
    extra = ''.join(fitted[shared_end:])
    if (record_shared or on_shared is not None) and shared_items and shared_text:
        shown_items = [item for item in shared_items if f'({item["id"]}' in shared_text]
        if shown_items:
            def log_shared(p=pid, a=agent, items=shown_items, size=len(shared_text), s=session, pn=pane):
                import lessons  # lessons imports this module
                return lessons.record_exposure(p, a, items, size, session=s, pane=pn)
            if on_shared is not None:
                on_shared(log_shared)
            else:
                log_shared()
    prompt = heading + title + intro + main + rules + open_items + tools + shared_text + extra
    return prompt, fixed_chars


def state(pid, home=None):
    """What the Project sheet shows."""
    settings = _settings_snapshot(pid, home)
    data, instructions_text, pinned = settings
    preview, fixed_chars = _render(pid, settings, home)
    return {'id': pid, 'name': data['name'], 'revision': data['revision'], 'budget': data['budget'],
            'budget_min': BUDGET_MIN, 'budget_max': BUDGET_MAX,
            'usable_budget_max': max(BUDGET_MIN, BUDGET_MAX - fixed_chars), 'instructions': instructions_text,
            'pins': pinned, 'notes': notes(pid), 'preview': preview,
            'chars': len(preview) - fixed_chars, 'fixed_chars': fixed_chars,
            'folder': str(bundle(pid))}


def has_context(pid, home=None):
    """True when the person gave agents in the session something: instructions, a pin, a note or an outcome.
    The Notes part that every project sends does not count."""
    _, instructions_text, pinned = _settings_snapshot(pid, home)
    return bool(instructions_text.strip() or pinned or has_notes(pid) or outcomes.for_project(pid))


def started_project(started):
    """The session project id from a pane's @project_rev."""
    return started.partition('+')[0].rpartition(':')[0]


def started_stack(started):
    """The stack project id from a pane's @project_rev, or '' when the agent started outside a stack."""
    return started.partition('+')[2].rpartition(':')[0]


def marks(run=subprocess.run, home=None):
    """For the sidebar: each session has project, context, revision, stale and moved. Read only: a session with
    no @project yet is left out. A pane is stale when its agent started with an older revision or another project
    (@project_rev, set by project_launch.py). The moved list has only the panes that lack a folder: they started in
    another project, or their stack project is not the one they started with (B631). The agent gets file access to
    both folders at start only, so /clear cannot fix those. A pane with no @project_rev did not start through Tether.
    A pane in a group (groups.py) started with "pid:rev+gpid:grev"; it is stale when either part changed."""
    import groups  # groups imports this module
    shown = run([paths.TMUX, 'list-panes', '-a', '-f', '#{==:#{@zoom_for},}', '-F',
                 '#{session_id}\t#{@project}\t#{pane_id}\t#{@project_rev}\t#{@group}\t#{@groups}'],
                capture_output=True, text=True, timeout=5)
    if shown.returncode:
        return {}
    out, revisions = {}, {}
    failed = set()
    for line in shown.stdout.splitlines():
        fields = line.split('\t', 5)
        if len(fields) not in (4, 6) or not ID.fullmatch(fields[1]):
            continue
        session_id, pid, pane, started = fields[:4]
        if session_id in failed:
            continue
        label, raw = fields[4:] if len(fields) == 6 else ('', '')
        if session_id not in out:
            try:  # One project's unreadable folder must not hide the marks of every other session (B741).
                data, instructions_text, pinned = _settings_snapshot(pid, home)
                context = bool(instructions_text.strip() or pinned or has_notes(pid) or outcomes.for_project(pid))
            except (OSError, ProjectError):
                failed.add(session_id)
                continue
            out[session_id] = {'project': pid, 'revision': data['revision'], 'stale': [], 'moved': [],
                               'context': context}
        mark = out[session_id]
        expected = f'{pid}:{mark["revision"]}'
        gpid = next((g['project'] for g in groups.parse(raw) if g['id'] == label), '') if label else ''
        if gpid:
            if gpid not in revisions:
                try:
                    revisions[gpid] = meta(gpid)['revision']
                except (OSError, ProjectError):
                    revisions[gpid] = None  # An unreadable stack leaves this pane unmarked, not every session.
            if revisions[gpid] is None:
                continue
            expected += f'+{gpid}:{revisions[gpid]}'
        if started and started != expected:
            mark['stale'].append(pane)
            start_pid = started_project(started)
            if ID.fullmatch(start_pid) and (start_pid != pid or (gpid and started_stack(started) != gpid)):
                mark['moved'].append(pane)
    return out


def unarchive(pid):
    """Move the newest archived bundle of pid back (an undo of the step that archived it). False when there is none
    or a live bundle has that id."""
    with _settings_lock(pid):
        folder = bundle(pid)
        if folder.exists():
            return False
        found = sorted((root() / '.archive').glob(f'{pid}-*'))
        if not found:
            return False
        shutil.move(str(found[-1]), str(folder))
        return True


def archive(pid):
    """Move a bundle to projects/.archive/ (merge keeps the other one). It can be moved back."""
    folder = bundle(pid)
    if folder.exists():
        with _settings_lock(pid):
            if folder.exists():
                target = root() / '.archive' / f'{pid}-{time.strftime("%Y%m%d-%H%M%S")}'
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.move(str(folder), str(target))
