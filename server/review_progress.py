"""Structured evidence for automatic review grants. Missing proof leaves the normal cap in place."""
import re

from notification_priority import status_line

FINDING = re.compile(r'[a-z][a-z0-9-]{0,39}')
GRANT = re.compile(r'(?:please\s+)?(?:tap\s+)?[“"]?allow 2 more rounds[”"]?(?: in tether)?\.?', re.I)
HEADING = re.compile(r'^(?:(#{1,6})[ \t]+)?[*_]*What I need from you[*_]*:[*_]*[ \t]*(.*)$', re.I)
END_ASK = re.compile(r'^(?:(#{1,6})[ \t]+|Next:)', re.I)
ITEM = re.compile(r'^(?:[0-9]+[.)]|[-*+•])[ \t]+(\S.*)$')
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
NEEDS_MAK = re.compile(r'^Needs Mak:[ \t]*yes\.?[ \t]*$', re.I)
MAX_IDS = 16


def terms(previous):
    prior = ', '.join(previous) if _ids(previous) and previous else 'none'
    return (
        f'\nFor a blocking verdict use stable finding IDs. Previous open IDs: {prior}. '
        'Keep the same ID when a finding stays open or returns. Mark an ID fixed only after checking this commit. '
        'Use up to 16 unique lowercase IDs with letters, digits or hyphens. Add these three lines before Needs you:\n'
        'Open finding IDs: <comma-separated IDs>\n'
        'Fixed finding IDs: <comma-separated previous IDs, or none>\n'
        'Needs Mak: <yes or no>\n'
    )


def _ids(value):
    return (isinstance(value, list) and len(value) <= MAX_IDS
            and all(isinstance(item, str) and item != 'none' and FINDING.fullmatch(item) for item in value)
            and len(set(value)) == len(value))


def needs_mak(reply):
    return any(NEEDS_MAK.fullmatch(re.sub(r'[*_`]', '', line).strip()) for line in reply.splitlines())


def parse(reply):
    _, lines = status_line(reply)
    if not lines or re.match(r'\s*(?:APPROVED|DEFERRED)\b', lines[0], re.I):
        return None
    fields = '\n'.join(lines).rstrip().rsplit('\n', 3)
    if len(fields) != 4 or not fields[0].strip():
        return None
    prefixes = ('Open finding IDs: ', 'Fixed finding IDs: ', 'Needs Mak: ')
    if not all(line.startswith(prefix) for line, prefix in zip(fields[1:], prefixes)):
        return None
    opened, fixed, ask = (line[len(prefix):].rstrip(' \t') for line, prefix in zip(fields[1:], prefixes))
    opened, fixed = opened.split(', '), [] if fixed == 'none' else fixed.split(', ')
    if _ids(opened) and _ids(fixed) and not set(opened) & set(fixed) and ask in ('yes', 'no'):
        return set(opened), set(fixed), needs_mak(reply)
    return None


def ready(reply):
    """An explicit request for Mak blocks a grant, except a plain request for more rounds."""
    if not isinstance(reply, str) or not reply.strip():
        return False
    status, lines = status_line(reply)
    if status != 'yes':
        return True
    if GRANT.fullmatch('\n'.join(lines).strip()):
        return True
    items, block_start, fence = [], None, ''
    section_depth = ask_depth = 0
    for line in lines:
        if match := FENCE.match(line):
            if not fence:
                fence = match[1]
            elif match[1].startswith(fence) and not match[2].strip():
                fence = ''
            continue
        if fence:
            continue
        plain = line.replace('**', '').replace('`', '').strip()
        if plain.lower().startswith('urgent:'):
            return False
        if heading := HEADING.fullmatch(plain):
            if heading[1]:
                section_depth = len(heading[1])
            block_start, ask_depth, plain = len(items), section_depth, heading[2].strip()
        elif heading := END_ASK.match(plain):
            if heading[1]:
                section_depth = len(heading[1])
            if not heading[1] or section_depth <= ask_depth:
                block_start = None
            continue
        if block_start is None or not plain:
            continue
        if item := ITEM.fullmatch(plain):
            items.append(item[1].strip('*_'))
        elif len(items) > block_start and line[:1].isspace():
            items[-1] += ' ' + plain
        else:
            items.append(plain)
    return bool(items) and not fence and all(GRANT.fullmatch(item) for item in items)


def advance(previous, binding, report, empty):
    """Track one verified worktree per reviewer. A gap keeps the rest of this task manual."""
    if not isinstance(previous, dict) or not binding or not report:
        return None, False
    head, folder, repo = binding
    if previous and (previous.get('folder') != folder or previous.get('repo') != repo
                     or not _ids(previous.get('open'))):
        return None, False
    opened, fixed, ask = report
    known = set(previous.get('open', ()))
    heads = previous.get('heads', [])
    closed = previous.get('fixed', [])
    if not isinstance(heads, list) or not isinstance(closed, list) or len(heads) >= 64:
        return None, False
    new_head = not empty and head not in heads
    verified = (known & fixed) if new_head else set()
    remaining = (known - verified) | opened
    if len(remaining) > MAX_IDS or not opened.isdisjoint(closed) or ask:
        return None, False
    progress = bool(known and new_head and known == fixed)
    return dict(folder=folder, repo=repo, open=sorted(remaining), fixed=sorted(set(closed) | verified),
                heads=[*heads, head] if head not in heads else heads, head=head), progress
