"""Guarded input and visible permission prompts for live agent tmux panes."""
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
import shlex
import sqlite3
import stat
import subprocess
import threading
import time
import unicodedata
import uuid

from antigravity import process_start, ROOT as AGY_ROOT, CACHE as AGY_CACHE, capture_notices, current_report, BUSY_STATES
import antigravity
import antigravity_provider
import approval_identity
from approval_labels import APPROVAL_ONCE, APPROVAL_REJECT, one_time_index, reject_index
import ask_bridge
from quota_notices import capture as capture_quota_notices
from codex_provider import PROFILE_NAME
import claude_hints
import codex_cells
import codex_efforts
import codex_wrap
from codex_wrap import _codex_minimum_cells
import detection_rules
import fallback_recorder
import groups
import login_flow
import model_picker
import paths
import procinfo
import window_size
import prompt_actions
import choice_state
from choice_state import terminal_columns as _terminal_columns
import claude_hooks
import permissions_dialog
import uploads

LAUNCHERS = {'codex': 'codex',
             'claude': 'claude',
             'antigravity': 'agy'}


# tmux allows spaces in session names. It turns . and : into _, so they are refused here instead.
SESSION_NAME = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9 _-]{0,62}[A-Za-z0-9_-])?')
NAME_HELP = 'Use letters, numbers, spaces, - or _ (up to 64), starting with a letter or number.'


def valid_name(name):
    return isinstance(name, str) and bool(SESSION_NAME.fullmatch(name))


def create_session(name, cwd, run=subprocess.run, *, command=()):
    if not valid_name(name):
        raise ValueError(NAME_HELP)
    import browser_cdp
    proxy = browser_cdp.active_proxy()
    env_values = proxy.live_env() if proxy is not None else {}
    if env_values and not any('\r' in s or '\x00' in s for s in (os.fspath(cwd), *(os.fspath(c) for c in command))):
        script = browser_cdp.new_session_script(name, cwd, '#{pane_id}', env_values=env_values, command=command)
        result = run([*paths.tmux_new_session(), 'start-server', ';', 'source-file', '-'],
                     input=script, capture_output=True, text=True, timeout=5)
    else:
        result = run([*paths.tmux_new_session(), 'new-session', '-d', '-s', name, '-c', cwd, '-P', '-F', '#{pane_id}', *command],
                     capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise RuntimeError('A session with that name already exists.' if 'duplicate session' in result.stderr
                           else 'Could not create the tmux session.')
    pane = result.stdout.strip()
    if not re.fullmatch(r'%\d+', pane):
        raise RuntimeError('Session creation could not be confirmed. Refresh the tabs before retrying.')
    if proxy is not None:
        proxy.sync_session(pane, run=run, mark=True)
    return pane


def resume_command(identifier, *, agent='claude', profile=None):
    """Build a resume command only from a validated agent, UUID, and profile."""
    if not isinstance(identifier, str) or not UUID.fullmatch(identifier.lower()):
        raise ValueError('Choose a valid chat id.')
    if agent not in ('claude', 'codex'):
        raise ValueError('Choose Claude or Codex.')
    if profile is not None and (not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile)):
        raise ValueError('Choose a supported Codex provider.')
    if agent == 'claude':
        return 'claude --resume ' + identifier
    return 'codex' + (f' -p {shlex.quote(profile)}' if profile is not None else '') + ' resume ' + identifier


def resume_session(name, cwd, identifier, run=subprocess.run, *, agent='claude', profile=None, owned=None):
    from sleep_state import send_resume

    command = resume_command(identifier, agent=agent, profile=profile)
    pane = create_session(name, cwd, run=run)
    # The pty buffers input even while the new shell starts.
    send_resume(run, pane, identifier, command, owned=owned)
    return pane


UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
SHELL_SUBSTITUTION = r"""\$\((?:[^()'"`\\]|'[^']*'|"[^"\\]*(?:\\[\s\S][^"\\]*)*"|\\[\s\S])*\)|`(?:[^`\\]|\\[\s\S])*`"""
SHELL_WORD_PART = rf"""[^\s;&|()<>'"\\`$]+|\\[\s\S]|'[^']*'|"[^"\\]*(?:\\[\s\S][^"\\]*)*"|{SHELL_SUBSTITUTION}|\$(?!\()"""
SHELL_REDIRECTION = r'(?:[0-9]+)?(?:<<<|<<-|<<|<>|<&|<|>>\|?|>\||>&|>|&>>?)'
SHELL_RESUME_TOKEN = re.compile(
    rf'(?P<redirect>{SHELL_REDIRECTION})|(?P<separator>;;|[;&|()\n])|[ \t]+|\#[^\n]*|(?P<word>(?:{SHELL_WORD_PART})+)')
SHELL_RESERVED = set('{ } if then else elif fi do done while until esac ! coproc'.split())
SHELL_HEADERS = {'for', 'select', 'case', 'function'}
SHELL_WRAPPERS = {'!', 'builtin', 'command', 'env', 'exec', 'nocorrect', 'noglob', 'nohup', 'time', 'wrapper'}
SHELL_ASSIGNMENT = re.compile(r'[a-zA-Z_][a-zA-Z_0-9]*=')
SHELL_INTERPRETERS = {'sh', 'bash', 'zsh', 'dash', 'ksh'}
SHELL_AGENT = re.compile(r'(?<![\w-])(?:claude|codex)(?![\w-])')
SHELL_RESUME_WORD = re.compile(r'(?<![\w-])(?:--resume|--continue|-r|-c|resume)(?![\w-])')
SHELL_UUID_REFERENCE = re.compile(rf'(?<![\w#-]){UUID.pattern}(?![\w#-])')
SHELL_PARAMETER = re.compile(r'\$[a-zA-Z_0-9{!?#*@\$-]')
SHELL_QUOTED_EXPANSION = re.compile(
    rf'\\[\s\S]|(?P<substitution>{SHELL_SUBSTITUTION})|(?P<unparsed>\$\(|`)|(?P<parameter>{SHELL_PARAMETER.pattern})')
SHELL_DOUBLE_ESCAPE = re.compile(r'\\([$`"\\\n])')
MAX_SHELL_DEPTH = 32
CODEX_VALUE_OPTIONS = set(('''-a --ask-for-approval -c --config -C --cd -i --image -m --model -o --output-last-message
    -p --profile -s --sandbox --add-dir --disable --enable --local-provider --output-schema --remote
    --remote-auth-token-env --thread-source --cyber-access-program''').split())
CODEX_SWITCH_OPTIONS = set(('''--all --approve-for-me --dangerously-bypass-approvals-and-sandbox
    --dangerously-bypass-hook-trust --ephemeral -h --help --ignore-rules --ignore-user-config
    --include-non-interactive --json --last --no-alt-screen --no-daemon --not-so-yolo --oss --search
    --skip-git-repo-check --strict-config --trust -V --version --worktree --yolo''').split())
CLAUDE_VALUE_OPTIONS = set(('''-n --add-dir --agent --agents --allowedTools --allowed-tools --append-system-prompt
    --append-system-prompt-file --autocompact --betas --debug-file --disallowedTools --disallowed-tools --effort
    --environment --fallback-model --file --input-format --json-schema --max-budget-usd --mcp-config --model --name
    --output-format --permission-mode --permission-prompts --plugin-dir --plugin-url --session-id --setting-sources
    --settings --system-prompt --system-prompt-file --thinking --tools''').split())
FOLDER_OPTIONS = {'-C', '--cd', '-w', '--worktree'}
LATEST_SCOPE_OPTIONS = {'--all', '--include-non-interactive', '--remote'}


class ResumeSyntaxError(RuntimeError):
    pass


class _UnparsedShell(ResumeSyntaxError):
    """The shell syntax is outside the subset that Tether can inspect."""


UNVERIFIED_RESUME = 'Tether could not verify the shell resume command. Use a literal chat id.'
UNVERIFIED_RESUME_FOLDER = 'Tether could not verify the folder for the latest chat. Specify a chat id.'


def _check_shell_substitution(raw, depth):
    code = raw[2:-1] if raw.startswith('$(') else raw[1:-1]
    if depth == MAX_SHELL_DEPTH:
        if _shell_mentions_resume(code):
            raise ResumeSyntaxError(UNVERIFIED_RESUME)
        return
    threads, latest = _shell_resume_targets(code, depth=depth + 1)
    if threads or latest:
        raise ResumeSyntaxError(UNVERIFIED_RESUME)


def _decode_shell_word(raw, depth):
    """Decode a shell word and keep track of expansions."""
    parts = []
    dynamic = False
    for part in re.finditer(SHELL_WORD_PART, raw):
        value = part.group()
        if value[0] == "'":
            parts.append(value[1:-1])
        elif value[0] == '"':
            content = value[1:-1]
            for match in SHELL_QUOTED_EXPANSION.finditer(content):
                if match.lastgroup == 'substitution':
                    _check_shell_substitution(match[0], depth)
                elif match.lastgroup == 'unparsed' and _shell_mentions_resume(content[match.end():]):
                    raise ResumeSyntaxError(UNVERIFIED_RESUME)
                dynamic |= match.lastgroup is not None
            parts.append(SHELL_DOUBLE_ESCAPE.sub(lambda match: match[1].removesuffix('\n'), content))
        elif value.startswith(('$(', '`')):
            _check_shell_substitution(value, depth)
            dynamic = True
            parts.append(value)
        elif value.startswith('\\'):
            if value != '\\\n':
                parts.append(value[1:])
        else:
            dynamic |= value == '$' and SHELL_PARAMETER.match(raw, part.start()) is not None
            dynamic |= any(char in value for char in '*?[{') or (part.start() == 0 and value.startswith('~'))
            parts.append(value)
    return (''.join(parts) if parts else None), dynamic


def _simple_shell_commands(message, depth):
    """Keep quoted operators in words and redirection operands out of argv."""
    command, redirected, expanded = [], [], set()
    at, redirecting, header = 0, False, ''
    while at < len(message):
        token = SHELL_RESUME_TOKEN.match(message, at)
        if token is None:
            if command or redirected:
                if not redirecting:
                    expanded.add(len(command))
                    command.append('')
                yield command, redirected, expanded
            raise _UnparsedShell(UNVERIFIED_RESUME)
        at = token.end()
        raw = token['word']
        if token['separator'] or header == 'function' and raw == '{':
            if redirecting:
                raise _UnparsedShell(UNVERIFIED_RESUME)
            if command or redirected:
                yield command, redirected, expanded
                command, redirected, expanded = [], [], set()
            header = ''
        elif header:
            continue
        elif token['redirect']:
            if redirecting or token['redirect'].lstrip('0123456789') in ('<<', '<<-'):
                raise _UnparsedShell(UNVERIFIED_RESUME)
            redirecting = True
        elif raw:
            if not command and not redirecting:
                if raw in SHELL_RESERVED:
                    continue
                if raw in SHELL_HEADERS:
                    header = raw
                    continue
            word, dynamic = _decode_shell_word(raw, depth)
            if word is not None:
                if dynamic and not redirecting:
                    expanded.add(len(command))
                (redirected if redirecting else command).append(word)
                redirecting = False
    if redirecting:
        raise _UnparsedShell(UNVERIFIED_RESUME)
    if command or redirected:
        yield command, redirected, expanded


def _shell_uuid(word):
    value = (word.partition('=')[2] if word.startswith('-') else word).lower()
    return value if UUID.fullmatch(value) else None


def _shell_launcher(command, expanded):
    """Resolve the command word through assignments and wrappers with known options."""
    pos, changed_cwd = 0, False
    while pos < len(command):
        word = command[pos]
        pos += 1
        if SHELL_ASSIGNMENT.match(word):
            continue
        if pos - 1 in expanded:
            raise _UnparsedShell(UNVERIFIED_RESUME)
        binary = os.path.basename(word)
        if binary not in SHELL_WRAPPERS:
            return binary, pos, changed_cwd
        while pos < len(command) and command[pos].startswith('-'):
            option = command[pos]
            pos += 1
            if option == '--':
                break
            if binary == 'command' and option in ('-v', '-V', '--help'):
                return '', len(command), changed_cwd
            if binary == 'env' and (option.startswith(('-C', '--chdir=')) or option == '--chdir'):
                changed_cwd = True
                pos += option in ('-C', '--chdir')
            elif binary == 'env' and option in ('-u', '--unset'):
                pos += 1
            elif binary == 'env' and (option in ('-i', '--ignore-environment', '-0', '--null')
                                      or option.startswith('--unset=')):
                continue
            elif (binary, option) not in (('command', '-p'), ('time', '-p')):
                # In particular, env -S and exec options can change how the remaining words are used.
                raise _UnparsedShell(UNVERIFIED_RESUME)
    return '', len(command), changed_cwd


def _shell_mentions_resume(text):
    text = text.translate(str.maketrans('', '', "'\"\\"))
    return SHELL_AGENT.search(text) and (SHELL_RESUME_WORD.search(text) or SHELL_UUID_REFERENCE.search(text.lower()))


def _shell_code(args):
    """Find the command string when a supported shell -c form has no positional arguments."""
    for index, word in enumerate(args):
        if re.fullmatch(r'-[il]*c[il]*', word) and index == len(args) - 2:
            return index + 1
        if word not in ('-l', '-i', '--login', '--norc', '--noprofile'):
            break
    return None


def _codex_resume(args, expanded):
    """Find the resume subcommand and its first positional operand, skipping flag operands."""
    positionals, flags = [], set()
    skip, images, end_options = False, False, len(args)
    dynamic_command, safe = False, True
    for index, word in enumerate(args):
        if index < end_options and index in expanded:
            safe = False
            if not positionals or [value for _, value in positionals] == ['exec']:
                dynamic_command = True
        if skip:
            skip = False
            continue
        if images and not word.startswith('-'):
            continue
        images = False
        if index < end_options and word == '--':
            end_options = index
            continue
        if index < end_options and word.startswith('-') and word != '-':
            flag, equals, _ = word.partition('=')
            if not flag.startswith('--') and flag[:2] in CODEX_VALUE_OPTIONS:
                flag = flag[:2]
            flags.add(flag)
            # The TUI accepts multiple operands for --image. exec resume takes one per flag.
            if flag in ('-i', '--image') and (not positionals or positionals[0][1] != 'exec'):
                images = True
            elif flag in CODEX_VALUE_OPTIONS:
                skip = flag == word and not equals
            elif flag not in CODEX_SWITCH_OPTIONS:
                safe = False
            continue
        positionals.append((index, word))
    # `exec` has its own resume subcommand. A prompt that happens to say "resume" is ordinary text.
    start = 1 if positionals and positionals[0][1] == 'exec' else 0
    if dynamic_command:
        raise ResumeSyntaxError(UNVERIFIED_RESUME)
    if len(positionals) <= start or positionals[start][1] != 'resume' or positionals[start][0] >= end_options:
        return None, None, flags
    targets = positionals[start + 1:]
    if not safe:
        raise ResumeSyntaxError(UNVERIFIED_RESUME)
    if '--last' in flags and (start or len(targets) <= 1):
        # exec gives --last precedence. The TUI uses a sole positional argument with --last as the prompt.
        return 'codex exec' if start else 'codex', None, flags
    if not targets or targets[0][0] in expanded or not UUID.fullmatch(targets[0][1].lower()):
        raise ResumeSyntaxError(UNVERIFIED_RESUME)
    return None, targets[0][1].lower(), flags


def _claude_resume(args, expanded):
    """Verify each --resume value, including the -r short option."""
    latest, targets, flags = False, [], set()
    skip, end = False, len(args)
    for index, word in enumerate(args):
        if skip:
            skip = False
            continue
        if word == '--':
            end = index
            break
        flag, equals, attached = word.partition('=')
        short_value = re.fullmatch(r'-([pc]*)([dnrw])([\s\S]*)', word)
        if short_value:
            latest |= 'c' in short_value[1]
            flag, attached = '-' + short_value[2], short_value[3]
            equals = bool(attached)
        flags.add(flag)
        if flag == '--continue' or re.fullmatch(r'-[pvc]*c[pvc]*', flag):
            latest = True
        if flag == '--from-pr':
            raise ResumeSyntaxError(UNVERIFIED_RESUME)
        if flag in CLAUDE_VALUE_OPTIONS:
            skip = not equals
        if flag not in ('--resume', '-r'):
            continue
        target_index = index if equals else index + 1
        target = attached if equals else args[target_index] if target_index < len(args) else ''
        if target_index in expanded or not UUID.fullmatch(target.lower()):
            raise ResumeSyntaxError(UNVERIFIED_RESUME)
        targets.append(target.lower())
        skip = not equals
    if any(index < end for index in expanded):
        raise ResumeSyntaxError(UNVERIFIED_RESUME)
    return latest, targets, flags


def _shell_resume_targets(message, *, depth=0, changed_cwd=False):
    threads, latest = [], []
    try:
        for command, redirected, expanded in _simple_shell_commands(message, depth):
            head, start, wrapper_cwd = _shell_launcher(command, expanded)
            args = command[start:]
            changed_cwd |= head in ('cd', 'pushd', 'popd') or wrapper_cwd
            if head in SHELL_INTERPRETERS and depth < MAX_SHELL_DEPTH and not redirected:
                code = _shell_code(args)
                if code is not None and all(index not in expanded for index in range(start, start + code + 1)):
                    inner_threads, inner_latest = _shell_resume_targets(args[code], depth=depth + 1,
                                                                      changed_cwd=changed_cwd)
                    threads.extend(inner_threads)
                    latest.extend(inner_latest)
                    continue
            if head in SHELL_INTERPRETERS or head in ('eval', 'xargs'):
                # A pipeline or a separate assignment can supply code or arguments here.
                raise _UnparsedShell(UNVERIFIED_RESUME)
            if head not in ('claude', 'codex'):
                continue
            arg_expansions = {index - start for index in expanded if index >= start}
            if head == 'claude':
                uses_latest, resume_ids, options = _claude_resume(args, arg_expansions)
                threads.extend(resume_ids)
                latest_form = head if uses_latest else None
            else:
                latest_form, target, options = _codex_resume(args, arg_expansions)
                if target:
                    threads.append(target)
            changed_cwd |= bool(FOLDER_OPTIONS.intersection(options))
            if latest_form:
                if changed_cwd or LATEST_SCOPE_OPTIONS.intersection(options):
                    raise ResumeSyntaxError(UNVERIFIED_RESUME_FOLDER)
                latest.append(latest_form)
            for word in args:
                if target := _shell_uuid(word):
                    threads.append(target)
                elif SHELL_UUID_REFERENCE.search(word.lower()):
                    raise ResumeSyntaxError(UNVERIFIED_RESUME)
            if any(SHELL_UUID_REFERENCE.search(word.lower()) for word in redirected):
                raise ResumeSyntaxError(UNVERIFIED_RESUME)
    except _UnparsedShell as exc:
        if threads or latest or _shell_mentions_resume(message):
            raise ResumeSyntaxError(UNVERIFIED_RESUME) from exc
    return tuple(dict.fromkeys(threads)), tuple(dict.fromkeys(latest))


def resume_targets(message, *, shell=False):
    """Return literal resume targets from the agent composer or a shell line."""
    words = message.split(None, 2) if isinstance(message, str) else []
    direct = ()
    if len(words) >= 2 and words[0] in ('/resume', 'resume') and UUID.fullmatch(words[1].lower()):
        direct = (words[1].lower(),)
    if shell and words:
        threads, latest = _shell_resume_targets(message)
        return tuple(dict.fromkeys((*direct, *threads))), latest
    return direct, ()


def fork_name(entry, entries):
    """The fork's name: the chat's name (agent, then pane, then tmux session) plus the next free number in that session."""
    base = ' '.join((entry.get('agent_name') or entry.get('pane_name') or entry.get('label') or 'chat').split())
    base = re.sub(r' \d+$', '', base)[:34].strip() or 'chat'
    taken = {other.get('agent_name') or other.get('pane_name') for other in entries if other.get('tmux_session') == entry.get('tmux_session')}
    number = 2
    while f'{base} {number}' in taken:
        number += 1
    return f'{base} {number}'


def start_folder(pane, run=subprocess.run):
    """The folder the pane started in, '' when the pane is gone. It applies when tmux gives no current path: for a live
    pane whose process has not run setsid yet, and for an exited pane that remain-on-exit keeps (tmux_merge._folder)."""
    return run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_start_path}'],
               capture_output=True, text=True, timeout=5).stdout.rstrip('\n')


def new_window_after(pane, run=subprocess.run, *, cwd=None, group=None, by_user=False, on_create=None, detached=False,
                     command=()):
    """Open after the source window, preserving its directory and manual size. The new pane joins the source pane's
    group (@group, groups.py), unless group is given: "" puts it in Unstacked, a group id in that group.
    by_user marks the placement before launch and tries to remove the new pane if marking fails.
    A caller with on_create receives the new pane before placement and owns cleanup on failure.
    detached keeps the current window of each attached client: a launch that no person started must not move a
    person's keys into the new pane before its own keys go in."""
    source = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{window_id}\t#{pane_current_path}\t#{@group}'],
                 capture_output=True, text=True, timeout=5)
    fields = source.stdout.rstrip('\n').split('\t', 1)
    if len(fields) == 2 and '\t' in fields[1]:
        fields[1], label = fields[1].rsplit('\t', 1)
    else:
        label = ''
    if len(fields) == 2 and fields[0] and not fields[1]:
        fields[1] = start_folder(pane, run)
    if source.returncode or len(fields) != 2 or not re.fullmatch(r'@[0-9]+', fields[0]) or not fields[1]:
        raise RuntimeError(source.stderr.strip() or 'Could not split the pane.')
    window, folder = fields
    label = label if group is None else group
    size = run([paths.TMUX, 'display-message', '-p', '-t', window,
                '#{window-size}\t#{window_width}\t#{window_height}'],
               capture_output=True, text=True, timeout=5)
    dimensions = size.stdout.strip().split('\t')
    if (size.returncode or len(dimensions) != 3
            or any(not re.fullmatch(r'[1-9][0-9]*', value) for value in dimensions[1:])):
        raise RuntimeError(size.stderr.strip() or 'Could not split the pane.')
    import browser_cdp
    browser_cdp.sync_session(pane, run=run, mark=True)
    result = run([paths.TMUX, 'new-window', '-a', *(['-d'] if detached else []), '-t', window, '-c', folder if cwd is None else cwd,
                  '-P', '-F', '#{pane_id}', *command], capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'Could not split the pane.')
    new_pane = result.stdout.strip()
    if not re.fullmatch(r'%[0-9]+', new_pane):
        raise RuntimeError('Pane creation could not be confirmed.')
    if on_create is not None:
        on_create(new_pane)
    set_option = ['set-option', '-p', '-t', new_pane]
    options = [*set_option, '@group', label] if re.fullmatch(r'g[0-9a-f]{8}', label or '') else []
    if by_user:
        if options:
            options.append(';')
        options.extend([*set_option, groups.BY, 'user'])
    if options:  # before any launch command is sent
        try:
            placed = run([paths.TMUX, *options], capture_output=True, text=True, timeout=5)
            if by_user and placed.returncode:
                raise RuntimeError(placed.stderr.strip() or 'Could not mark the new tab as user-placed.')
        except (OSError, RuntimeError, subprocess.SubprocessError):
            if by_user and on_create is None:
                try:
                    run([paths.TMUX, 'kill-pane', '-t', new_pane], capture_output=True, text=True, timeout=5)
                except (OSError, subprocess.SubprocessError):
                    pass  # Report the marking failure even if cleanup also fails.
            raise
    if dimensions[0] == 'manual':
        run([paths.TMUX, 'resize-window', '-t', new_pane, '-x', dimensions[1], '-y', dimensions[2]],
            check=True, capture_output=True, text=True, timeout=5)
    return new_pane


def fork_chat(entry, entries, cwd, run=subprocess.run):
    """Open a new window in the pane's tmux session with a copy of its chat: `claude --resume ID --fork-session` or `codex fork ID`.
    The original chat is not touched. Returns (pane, name)."""
    agent, thread = entry.get('agent'), entry.get('thread')
    if agent not in ('claude', 'codex'):
        raise ValueError('Only Claude and Codex chats can be copied to a new chat.')
    if not isinstance(thread, str) or not UUID.fullmatch(thread) or entry.get('pending_conversation'):
        raise ValueError('Send a first message in this chat, then try again.')
    import spend_guard
    spend_guard.check_profile(agent, entry.get('codex_profile'))  # a copy of a Foundry chat runs on Foundry
    name = fork_name(entry, entries)
    try:
        pane = new_window_after(entry['id'], run, cwd=cwd)
    except RuntimeError as error:
        raise RuntimeError('Could not open a new window in this tmux session.') from error
    # A copy keeps the provider of the chat it copies (codex -p foundry), whatever new panes use now.
    profile = entry.get('codex_profile') if agent == 'codex' else None
    command = (f"claude --resume {thread} --fork-session --name {shlex.quote(name)}" if agent == 'claude'
               else f"codex fork -p {profile} {thread}" if isinstance(profile, str) and PROFILE_NAME.fullmatch(profile)
               else f"codex fork {thread}")
    run([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_name', name, ';', 'set-option', '-p', '-t', pane, '@chat_name_at', str(int(time.time() * 1000))],
        check=True, capture_output=True, timeout=5)
    # The pty buffers input even while the new shell starts.
    run([paths.TMUX, 'send-keys', '-t', pane, '-l', command], check=True, capture_output=True, timeout=5)
    run([paths.TMUX, 'send-keys', '-t', pane, 'Enter'], check=True, capture_output=True, timeout=5)
    return pane, name


# OSC sequences such as terminal links (ESC ]8;id=…;file:///… ESC \\). A styled capture keeps them; only colors are wanted.
OSC = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')


def capture(entry, run=subprocess.run, styled=False, *, join_wrapped=False, draft_width=False):
    command = [paths.TMUX, 'capture-pane', *(['-e'] if styled else []), *(['-J'] if join_wrapped else []),
               '-p', '-t', entry['id']]
    if draft_width:
        command += [';', 'display-message', '-p', '-t', entry['id'], 'tether-width=#{pane_width}']
    text = run(command, check=True, capture_output=True, text=True, timeout=5).stdout
    return OSC.sub('', text) if styled else text


def capture_with_width(entry, run=subprocess.run):
    """A styled capture and the pane width from the same tmux command, so the width binds this exact screen (the
    Codex frame rules, codex_frame_state). The width is None when tmux did not report it."""
    return split_pane_width(capture(entry, run, styled=True, draft_width=True))


def _capture_with_cursor(entry, run):
    """capture_with_width, plus the cursor's (column, row) from the same tmux command, or None unless the pane is in the
    alternate screen and shows its cursor: only there do Codex's rows end at the last row of the pane, and Codex
    shows the cursor only while its composer has the focus."""
    display = [';', 'display-message', '-p', '-t', entry['id']]
    command = [paths.TMUX, 'capture-pane', '-e', '-p', '-t', entry['id'],
               *display, 'tether-cursor=#{alternate_on},#{cursor_flag},#{cursor_x},#{cursor_y}',
               *display, 'tether-width=#{pane_width}']
    text = run(command, check=True, capture_output=True, text=True, timeout=5).stdout
    styled, width = split_pane_width(OSC.sub('', text))
    if cursor := re.search(r'(?:^|(?<=\n))tether-cursor=(\d),(\d),(\d+),(\d+)\n\Z', styled):
        proved = cursor[1] == cursor[2] == '1'
        return styled[:cursor.start()], width, (int(cursor[3]), int(cursor[4])) if proved else None
    return styled, width, None


def split_pane_width(captured):
    """(screen, width) from a capture taken with draft_width=True; width is None when tmux did not answer it."""
    if geometry := re.search(r'(?:^|(?<=\n))tether-width=(\d+)\n?\Z', captured):
        return captured[:geometry.start()], int(geometry[1])
    return captured, None


def capture_screen(entry, lines=80, run=subprocess.run):
    """The last `lines` lines of the pane (scrollback included), for the read-only live screen view."""
    lines = max(20, min(int(lines), 500))
    text = run([paths.TMUX, 'capture-pane', '-p', '-t', entry['id'], '-S', '-' + str(lines)],
               check=True, capture_output=True, text=True, timeout=5).stdout
    return '\n'.join(line.rstrip() for line in text.rstrip().splitlines()[-lines:])[-200000:]


COUNTDOWN = re.compile(r'(block\s+this\s+request\s+in\s+)(?:\d+[:hms.]?\s?)+', re.I)
AUTO_BLOCK_NOTICE = detection_rules.pattern('claude', 'AUTO_BLOCK_NOTICE', groups=2)


def claude_auto_block(screen, card=None):
    """Read the auto-block countdown immediately above the approval question. `card`: approval(screen, True)."""
    card = approval(screen, True) if card is None else card
    if card is None:
        return None
    tail = [line.strip() for line in card['text'].rstrip().splitlines()[-3:]]
    for count, line in enumerate(reversed(tail), 1):
        if line.startswith('⚠ Claude Code will automatically block this request in'):
            match = AUTO_BLOCK_NOTICE.fullmatch(' '.join(tail[-count:]))
            if match:
                # The card hides box rules. Check the physical rows so command text stays inside its box.
                rows = '\n'.join(row.strip() for row in ANSI_SGR.sub('', screen).splitlines())
                above, _, _ = rows.rpartition('\nDo you want to proceed?\n')
                if above.rstrip().splitlines()[-count:] == tail[-count:]:
                    return int(match[1]) * 60 + int(match[2])
            break
    return None


DIALOG_FRAME = detection_rules.pattern('common', 'DIALOG_FRAME')
APPROVAL_QUESTION = detection_rules.pattern('common', 'APPROVAL_QUESTION')
# The second and later rows of a Claude permission prompt. Claude Code 2.1.337 builds them from fixed words around
# paths and command names (its consent-row factory); a path prints bold and may be absolute, ~/ or relative.
CLAUDE_PERMISSION_ALLOW = re.compile(
    r"Yes, and don[’']t ask again for:? [^\s…][^…]*"
    r"|Yes, and always allow access to [^\s…][^…]* (?:from this project|for this session(?: \(shift\+tab\))?)"
    r"|Yes, allow reading from [^\s…][^…]* (?:during this session|from this project)"
    r"|Yes, and allow access to [^\s…][^…]* and [^\s…][^…]* commands"
    r"|Yes, and allow [^\s…][^…]* access and [^\s…][^…]* commands"
    r"|Yes, and allow Claude to edit files in (?:this project's \.claude|its ~/\.claude) folder for this session"
    r"|Yes, and switch to auto mode · auto mode handles these prompts for you"
    r"|Yes, and switch to accept edits \(auto-approve file edits and common file commands\) for this session"
    r"(?:; Yes, and always allow access to /[^…]+ for this session)? \(shift\+tab\)"
)
CLAUDE_PERMISSION_REJECT = {'No', 'No, and tell Claude what to do differently (esc)',
                            'No, explain what must change', 'No, explain what must change before retrying'}
CLAUDE_PLAN_ALLOW = {'Yes, and auto-accept edits', 'Yes, and use auto mode', 'Yes, manually approve edits'}
CLAUDE_APPROVAL_TITLE = re.compile(
    r"\s*(?:Bash command|Edit file|Read file|Create file|Write file|Command:?|Requesting permission for:|"
    r"Accessing workspace:|Here is Claude's plan:|Ready to code\?)\s*$"
)
# The folder-trust card of Claude Code 2.1.353: its title sits directly under the rule and names what Yes trusts. Each
# title has one Yes row. Earlier versions start with "Accessing workspace:" and ask "Quick safety check".
CLAUDE_TRUST_CARDS = {
    'Trust this folder?': 'Yes, I trust this folder',
    'Trust this repository?': 'Yes, I trust this repository',
    'Trust this repository and your home folder?': 'Yes, I trust this repository and my home folder',
}
CLAUDE_TRUST_BODY = re.compile(r'(?:This is your home folder, so Yes lasts for this session only\. )?'
                               r'Files here can run code without asking\. Learn more')
CLAUDE_PLAN_QUESTION = re.compile(r"(?:Claude has written up a plan.*)?Would you like to proceed\?|Ready to code\?", re.I)
CLAUDE_PERMISSION_QUESTION = re.compile(r'Do you want to proceed\?|Run this command\?|Do you want to (?:make this edit|create) .+\?')
CLAUDE_APPROVAL_FOOTER = {
    'Enter to confirm', 'Esc to cancel', 'Tab to amend', 'ctrl+x r to report unwanted prompt',
}


def _known_claude_hints(row):
    """The footer row in the earlier case when every hint is a known approval hint, else None."""
    known = claude_hints.key_case(row)
    return known if all(part in CLAUDE_APPROVAL_FOOTER for part in known.split(' · ')) else None
CLAUDE_CLOSING_RULE = re.compile(r'─{10,}(?: \S(?:.*\S)? ─{1,3})?')
APPROVAL_CHOICE_ROW = re.compile(r'^\s*([>❯›]?)\s*(\d+)\.\s+(.+)')
TRUST_CHOICE_ROW = re.compile(r'^\s*([>❯›]?)\s*((?:Yes|No|Trust|Don.t trust|Do not trust|Exit)\b[^?]*)$')


def joined_lines(lines):
    """Fold physical rows for phrase detection; keep the original rows for identities and labels."""
    return ' '.join(line.strip() for line in lines)


AGY_COMMAND_QUESTION = 'Run this command?'
# The path row of a diff chooser: the path, then the line counts "+3", "+1 -1" or, for a delete-only edit, "-2". agy
# drops the counts when the pane is too narrow and then cuts the path with no mark, so a row without them is refused
# (live, 1.5.30 at 34 and 30 columns).
AGY_DIFF_HEAD = re.compile(r'(?P<path>\S.*?)  (?:\+(?P<added>\d+)(?: -(?P<removed>\d+))?|-(?P<deleted>\d+))')
# One diff row: the line number, then + or -, then the text. agy shows no context rows (live, 1.5.30).
AGY_DIFF_ROW = re.compile(r' *\d+  ([+-])(?:  .*)?')


def agy_hints(*rows):
    """Each key-hint row in both exact spellings: agy 1.6.6 and older capitalize the action ("↑/↓ Navigate"), 1.6.7 does
    not ("↑/↓ navigate", B2000), but keeps "Keyboard:". A row that mixes the two matches neither."""
    return (*rows, *(row.lower().replace('keyboard: ', 'Keyboard: ') for row in rows))


AGY_DIFF_FOOTERS = tuple((row, ' · tab ' in row) for row in agy_hints(*(
    f'  ↑/↓ Navigate{amend} · f full diff{review}'
    for amend in ('', ' · tab Amend') for review in ('', ' · ctrl+r Review'))))
# With No selected, a pane too narrow for the whole footer (under 40 columns) shows it on two rows (live, 1.6.4, 34 to
# 39 columns, fixtures/antigravity_1.6.4_narrow; B1544). _agy_unwrap_footer reads them as the one footer.
AGY_DIFF_NO_FOOTER = '  ↑/↓ Navigate · tab Amend · f full diff'
AGY_DIFF_NO_ROWS = ['  ↑/↓ Navigate · tab Amend', '  f full diff']
# agy 1.6.7 instead breaks every chooser footer that is wider than the pane between two hints (_agy_wrap_footer).
# The Antigravity choosers Tether answers, keyed by their one-line question, as captured live (B967, B1359): the
# 1.5.25 command chooser (fixtures/antigravity_1.5.25_approval, the same in 1.5.30) and the 1.5.30 file choosers
# (fixtures/antigravity_1.5.30_approval). A file chooser stands under its title and a rule, then a blank row and the
# request: the path with the whole diff, or "Read: PATH". `footers` holds each known footer row with whether it names
# "tab Amend": a diff chooser does exactly while its No row is selected (None: the chooser has no such rule). Its
# footer may gain one known row (`extra`). agy 1.5.30 has no file-delete tool: a delete is a "Run this command?"
# request. The 2-row command chooser is AGY_SHORT_COMMAND. The MCP tool chooser is AGY_MCP_QUESTION (B1360), the URL
# chooser AGY_HOST_QUESTION (B1532). Any other agy question was not captured: it stays read-only.
AGY_MCP_QUESTION = 'Allow calling this tool?'
AGY_HOST_QUESTION = 'Allow access to this URL?'
AGY_CHOOSERS = {
    AGY_COMMAND_QUESTION: {
        'title': None, 'head': None,
        'rows': (re.compile(r'Yes, run command'),
                 re.compile(r"Yes, and always allow in this conversation for commands that start with '([^'\n]+)'"),
                 re.compile(r"Yes, and always allow for commands that start with '([^'\n]+)' \(Persist to settings\.json\)"),
                 re.compile(r'No, cancel')),
        'footers': tuple((row, None) for row in agy_hints('  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command')),
        'extra': None},
    'Allow creation of this file?': {
        'title': 'Create file', 'head': AGY_DIFF_HEAD,
        'rows': (re.compile(r'Yes, allow creation'), re.compile(r'No, deny creation')),
        'footers': AGY_DIFF_FOOTERS, 'extra': None},
    'Accept this file edit?': {
        'title': 'Pending edit', 'head': AGY_DIFF_HEAD,
        'rows': (re.compile(r'Yes, accept this change'), re.compile(r'No, reject this change')),
        # agy shows it after an Esc: the edit chooser takes 1 or 2 only (live, 1.5.30).
        'footers': AGY_DIFF_FOOTERS,
        'extra': re.compile(r'Esc disabled during file edits — press 1 to accept or 2 to reject\.')},
    'Allow access to this file?': {
        'title': 'File access', 'head': re.compile(r'Read: (?P<path>\S.*)'),
        'rows': (re.compile(r'Yes, allow access'), re.compile(r'No, deny access')),
        'footers': tuple((row, None) for row in agy_hints('  ↑/↓ Navigate')), 'extra': None},
    # B1360 (fixtures/antigravity_1.5.30_mcp): agy asks before each MCP tool call. The request is the "SERVER/TOOL"
    # row, which rows 2, 3, 5 and 6 repeat in quotes (_agy_chooser checks that they name it). At 50 columns those rows
    # wrap at the left edge. The screen shows no arguments. "tab Amend" shows on every row; "ctrl+r Review" while agy
    # has an artifact to review. Tether answers row 1 and row 4 only: the others change agy's standing permissions.
    AGY_MCP_QUESTION: {
        'title': 'MCP', 'head': re.compile(r"(?P<path>[^\s/']+/[^\s']+)"), 'mcp': True,
        'rows': (re.compile(r'Yes, allow tool call'),
                 re.compile(r"Yes, and always allow tool '([^'\n]+)' in this conversation"),
                 re.compile(r"Yes, and always allow tool '([^'\n]+)' \(Persist to settings\.json\)"),
                 re.compile(r'No, deny tool call'),
                 re.compile(r"No, and always deny tool '([^'\n]+)' in this conversation"),
                 re.compile(r"No, and always deny tool '([^'\n]+)' \(Persist to settings\.json\)")),
        'footers': tuple((row, None) for row in agy_hints('  ↑/↓ Navigate · tab Amend',
                                                          '  ↑/↓ Navigate · tab Amend · ctrl+r Review')),
        'extra': None},
    # B1532 (fixtures/antigravity_1.5.32_url): agy asks before an MCP tool opens a URL. The same six-row chooser and the
    # same rules ('mcp'); the request row is the host, not the whole URL (_agy_url_has_host).
    AGY_HOST_QUESTION: {
        'title': 'Browser action', 'mcp': True,
        'head': re.compile(r'(?P<path>[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::\d{1,5})?)'),
        'rows': (re.compile(r'Yes, allow access'),
                 re.compile(r"Yes, and always allow access to '([^'\n]+)' in this conversation"),
                 re.compile(r"Yes, and always allow access to '([^'\n]+)' \(Persist to settings\.json\)"),
                 re.compile(r'No, deny access'),
                 re.compile(r"No, and always deny access to '([^'\n]+)' in this conversation"),
                 re.compile(r"No, and always deny access to '([^'\n]+)' \(Persist to settings\.json\)")),
        'footers': tuple((row, None) for row in agy_hints('  ↑/↓ Navigate · tab Amend',
                                                          '  ↑/↓ Navigate · tab Amend · ctrl+r Review')),
        'extra': None},
}
# The command chooser after the same command was denied in this conversation (B1541, fixtures/antigravity_1.6.4_denied):
# the four known rows, then two that deny it for good. Every row is on one line at 120 columns; at 50 columns rows 2, 3,
# 5 and 6 wrap at the left edge. Tether answers rows 1 and 4 only ('denied'): the others change agy's standing
# permissions. "ctrl+r Review" was not captured here, so a footer with it refuses.
AGY_DENIED_COMMAND = {
    **AGY_CHOOSERS[AGY_COMMAND_QUESTION], 'denied': True,
    'rows': (*AGY_CHOOSERS[AGY_COMMAND_QUESTION]['rows'],
             re.compile(r"No, and always deny for commands that start with '([^'\n]+)' in this conversation"),
             re.compile(r"No, and always deny for commands that start with '([^'\n]+)' \(Persist to settings\.json\)"))}
AGY_DENIED_ROWS = ('This row changes Antigravity\'s standing permissions for the command, so Tether does not send it. '
                   'Tether answers this request only: Yes or No. To choose this row, open the terminal.')
AGY_MCP_KEYS = ('Answer Antigravity\'s "Allow calling this tool?" with Allow or Deny on its card: Tether checks the '
                'chooser before each key. A key sent from here could choose a row that changes Antigravity\'s standing '
                'permissions. To always allow or always deny the tool, open the terminal.')
AGY_MCP_ROWS = ('This row changes Antigravity\'s standing permissions for the tool, so Tether does not send it. '
                'Tether answers this call only: Allow or Deny. To choose this row, open the terminal.')
# B1360 r3 #4: without the transcript the card cannot name the call, so Deny says that it answers any call on screen.
# Kept short: at 320 px a longer text pushes Deny under the composer.
AGY_MCP_UNCONFIRMED = ('Tether cannot confirm this tool call in Antigravity\'s transcript, so it offers only Deny: '
                       'it answers whichever call is on screen when it arrives. To allow, open the terminal.')
AGY_HOST_KEYS = ('Answer Antigravity\'s "Allow access to this URL?" with Allow or Deny on its card: Tether checks the '
                 'chooser before each key. A key sent from here could choose a row that changes Antigravity\'s standing '
                 'permissions. To always allow or always deny the site, open the terminal.')
AGY_HOST_ROWS = ('This row changes Antigravity\'s standing permissions for the site and its subdomains, so Tether does '
                 'not send it. Tether answers this request only: Allow or Deny. To choose this row, open the terminal.')
AGY_HOST_UNCONFIRMED = ('Tether cannot confirm this URL in Antigravity\'s transcript, so it offers only Deny: it answers '
                        'whichever request is on screen when it arrives. To allow, open the terminal.')
# For each six-row chooser ('mcp'): the refusal for a row that changes standing permissions, and for Allow unproved.
AGY_MCP_REFUSALS = {AGY_MCP_QUESTION: (AGY_MCP_ROWS, AGY_MCP_UNCONFIRMED),
                    AGY_HOST_QUESTION: (AGY_HOST_ROWS, AGY_HOST_UNCONFIRMED)}
# A card shows this much of a longer URL: at 320 px a longer text pushes Deny under the composer. agy shows only the host.
AGY_URL_SHOWN = 90
# The 4-row and 6-row command choosers (B1382, fixtures/antigravity_1.6.4_command) show the request of the 2-row one
# below. agy cuts a long command ("..." or "⋯ (8 lines hidden)"), wraps it at the left edge and drops the space there,
# and starts each line of a multi-line command with 3 spaces. Approve and the "always allow" rows need the command of
# this process's own transcript to be exactly what those rows show (_agy_rows_are). Otherwise: No only.
# The 2-row "Run this command?" chooser (B1391, fixtures/antigravity_1.5.30_approval/command_short_*): agy asks it to
# run a command outside the sandbox after the sandboxed run failed, and in accept-edits mode. Its request is
# "Requesting permission for:", then the command (first row indented 3 spaces, wrapped rows at the left edge), under
# the "Command" title, a rule, a blank row and an optional "Reason: ..." paragraph (_agy_command_request). agy cuts a
# long command to 6 rows with "...", and a short pane drops the title. No needs only the chooser as captured; Approve
# also needs a one-row command under the title and the same command in this process's own transcript
# (agy_confirm_command). Only the bound approval answers it: the server refuses raw keys (B1391 r1 #3).
AGY_SHORT_COMMAND = {
    'title': 'Command', 'head': None, 'short': True,
    'rows': (re.compile(r'Yes, run command'), re.compile(r'No, cancel')),
    # "ctrl+r Review" shows while agy has an artifact to review (live, 1.5.30).
    'footers': tuple((row, None) for row in agy_hints(
        '  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command',
        '  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command · ctrl+r Review')),
    'extra': None}
AGY_REQUEST_HEAD = 'Requesting permission for:'
# In a pane under 39 columns agy 1.6.4 breaks that row at the pane's edge as if its color codes took columns, so a piece
# of the row, a piece of a color code or nothing stands on a row of its own. By pane width, exactly as captured
# (fixtures/antigravity_1.6.4_narrow, B1544); any other break refuses.
AGY_SPLIT_HEAD = {38: ('Requesting permission for:', 'm'), 37: ('Requesting permission for:', '[m'),
                  36: ('Requesting permission for:', ''), 35: ('Requesting permission for', ':'),
                  34: ('Requesting permission fo', 'r:')}
AGY_COMMAND_NOT_WHOLE = ('Tether cannot confirm the whole command that Antigravity asks to run, so it offers only No. '
                         'Open the terminal to read the command and run it there.')
AGY_COMMAND_KEYS = ('Answer Antigravity\'s "Run this command?" with the buttons on its card: Tether checks the command '
                    'before each key. A key sent from here could answer a command the card does not show.')
# B1415: agy's file choosers ("Allow creation of this file?", "Accept this file edit?", "Allow access to this file?").
AGY_FILE_KEYS = ('Answer Antigravity\'s file question with the buttons on its card: Tether checks the chooser before '
                 'each key. A key sent from here could answer a file the card does not show. To choose another row, '
                 'open the terminal.')
# The agy version Tether captured each chooser on: the 2-row and 4-row command choosers, the file choosers and the MCP
# chooser (fixtures/antigravity_1.5.30_approval, antigravity_1.5.30_mcp).
AGY_SHORT_VERSION = '1.5.30'
AGY_HOST_VERSION = '1.5.32'  # the URL chooser (fixtures/antigravity_1.5.32_url)
AGY_DENIED_VERSION = '1.6.7'  # AGY_DENIED_COMMAND


def agy_short_note(entry, checked=AGY_SHORT_VERSION):
    """The version note for every refusal on an agy chooser Tether knows (B1391 r1 #7, r2 #4, B1415): `checked` is the
    agy version Tether captured it on. The note names the version agy reports for this tab, or says it is unknown."""
    version = _agent_version(entry) if entry else None
    if not version:
        return (f' The Antigravity CLI version of this tab is unknown. '
                f'Tether checked this question on Antigravity CLI {checked}.')
    other = f' This tab runs Antigravity CLI {version}.' if version != checked else ''
    return f' Tether knows this question from Antigravity CLI {checked}.{other}'


def agy_other_question_note(entry):
    """The version note for a refusal on an agy question Tether does not know (B1415 r1 #1, #6): the version agy
    reports for this tab, or that it is unknown, and the version Tether checked agy's choosers on."""
    version = _agent_version(entry) if entry else None
    tab = f' This tab runs Antigravity CLI {version}.' if version else ' The Antigravity CLI version of this tab is unknown.'
    return f'{tab} Tether checked Antigravity\'s questions on Antigravity CLI {AGY_SHORT_VERSION}.'


# B1415 r1 #1: a row of a numbered list, with or without a cursor mark: "> 1. Yes", "  2) No". agy numbers its rows
# from 1, so a wrapped line that starts "0. " is not one (fixtures/antigravity_1.5.25_tasks/overlay_tasks_40).
AGY_OPTION_ROW = re.compile(r'\s*(?:[>❯›]\s*)?([1-9]\d?)[.)]\s+\S')


def agy_question_on_screen(lines):
    """B1415 r2 #1, #7: True when the screen shows a numbered row ("> 1. Yes", "2) No") that agy's composer does not
    prove to be transcript text. On every agy chooser in the fixtures the chooser takes the composer's place, so a row
    counts as transcript only when a complete composer (antigravity_input_box's frame) is below it, outside the frame.
    Any other numbered row may belong to a question that Antigravity waits on, known or not, whole or not: a list with
    a blank line or a wrapped row in it, a list whose question scrolled off, rows inside the composer frame, or a
    screen with no composer. Every raw route on an agy pane refuses on such a screen. A panel whose whole layout
    Tether verifies (antigravity_panel, such as /feedback's numbered categories) is not a question: it takes only its
    own keys."""
    rows = [line.rstrip() for line in lines]
    numbered = [at for at, row in enumerate(rows) if AGY_OPTION_ROW.match(row)]
    if not numbered or antigravity_panel(rows):
        return False
    box = _antigravity_composer(rows)
    return not box or numbered[-1] >= box[0] - 1  # box[0] - 1 is the composer's top rule


def agy_question_refusal(entry, screen):
    """B1415 r2 #1, #5: the one classifier for an agy question on screen. Every raw route (key, type, menu, pick)
    raises what it returns before it reads a composer or a panel, and every other agy refusal (Stop, a stale bound
    answer) takes its version note from it (agy_screen_note). Returns None when no question shows.
    Folder trust has its own card. Every approval Tether detects refuses, actionable or not, and so does any numbered
    row the composer does not prove to be transcript (agy_question_on_screen)."""
    lines = screen.splitlines()
    card = approval(screen, agent='antigravity')
    if card and card.get('_trust'):
        return AntigravityTrustRequired(entry)
    if card and card['_agy_question'] == AGY_HOST_QUESTION or agy_mcp_question_screen(lines, AGY_HOST_QUESTION):
        return AntigravityHostKeyRefused(entry)
    if card and card['_agy_mcp'] or agy_mcp_question_screen(lines):
        return AntigravityMcpKeyRefused(entry)
    if card and card['_agy_run_question'] or agy_run_question_screen(lines):
        return AntigravityCommandKeyRefused(entry, agy_run_version(screen))
    if card and card['_agy_question']:
        if card['_agy_question'] == AGY_COMMAND_QUESTION:
            checked = AGY_DENIED_VERSION if card['_agy_denied'] else agy_run_version(screen)
            return AntigravityCommandKeyRefused(entry, checked)
        return AntigravityFileKeyRefused(entry)
    if card or agy_question_on_screen(lines):
        # A known chooser in a form Tether cannot parse gets its own message; any other question the general one.
        return agy_question_words(entry, screen) or AntigravityQuestionKeyRefused(entry)
    # B1415 r3 #3: agy's status report is a second signal that does not depend on the screen. While it says a tool
    # waits for confirmation, _live_status shows an approval, so a raw key, typed text and Stop refuse as well.
    if entry and current_report(entry).get('tool_confirmation_pending'):
        return AntigravityToolPendingRefused(entry)
    return None


def refuse_agy_question_screen(entry, screen):
    """B1415 r1 #1: the check every raw route on an agy pane runs first (agy_question_refusal)."""
    if refusal := agy_question_refusal(entry, screen):
        raise refusal


def agy_screen_note(entry, screen):
    """B1415 r1 #6, r2 #5: the version note for a refusal on an agy screen. A question takes the note of the refusal
    the raw routes give on the same screen (agy_question_refusal), so Stop, a stale bound answer and a raw key name
    the same versions. Any other screen names AGY_CHECKED_VERSION (agy_screen_changed)."""
    refusal = agy_question_refusal(entry, screen) if screen is not None else None
    return refusal.note if refusal else agy_screen_changed(entry)


# The agy version Tether captured the folder-trust question on (fixtures/antigravity_1.5.25_trust).
AGY_TRUST_VERSION = '1.5.25'


def agy_trust_note(entry):
    version = _agent_version(entry) if entry else None
    tab = f' This tab runs Antigravity CLI {version}.' if version else ' The Antigravity CLI version of this tab is unknown.'
    return f'{tab} Tether checked this question on Antigravity CLI {AGY_TRUST_VERSION}.'


def _agy_question_rows(lines, at):
    """The rows of a chooser under its question at `at`, and whether agy's "esc to cancel" row follows. Rows numbered
    "1." count up to that row, as before. Rows numbered another way ("1)") or not at all count as the lines of the
    first block that start with agy's 2-column cursor gutter ("> " or "  ") and text. Lines at the left edge are
    wrapped parts of the row above, so they never count (B1360 r1 #5)."""
    numbered = gutter = 0
    block = True
    for line in lines[at + 1:]:
        if line.startswith('esc to cancel'):
            return numbered or gutter, True
        if not line.strip():
            block = block and not gutter
            continue
        numbered += bool(re.match(r'\s*[>❯›]?\s*\d+\.\s', line))
        gutter += bool(block and re.match(r'(?:[>❯›] |  )(?! )\S', line))
    return numbered or gutter, False


def agy_mcp_question_screen(lines, question=AGY_MCP_QUESTION):
    """True when the screen shows agy's "Allow calling this tool?" (or AGY_HOST_QUESTION) at any indent, at least one row
    under it, numbered or not, and agy's "esc to cancel" row further down: that chooser, known or not (B1360, B1532). No
    raw key answers it, and its refusals name the agy version Tether captured it on."""
    lines = [line.rstrip() for line in lines]
    for at, line in enumerate(lines):
        if line.strip() == question:
            rows, cancel = _agy_question_rows(lines, at)
            if rows and cancel:
                return True
    return False


def agy_run_question_screen(lines):
    """True when the screen ends with agy's "Run this command?" question at any indent, then fewer rows than the 4-row
    chooser of agy 1.5.29 (rows the parser may not know, such as "Decline", numbered or not), then agy's "esc to
    cancel" row. Its refusals name agy 1.5.30, and no raw key answers it (B1391 r2 #4, B1360 r1 #5). Wrapped lines at
    the left edge do not count as rows, so a changed 4-row chooser keeps the agy_screen_changed note."""
    lines = [line.rstrip() for line in lines]
    for at in range(len(lines) - 1, -1, -1):
        if lines[at].strip() == AGY_COMMAND_QUESTION:
            rows, cancel = _agy_question_rows(lines, at)
            return cancel and 0 < rows < 4
    return False


def agy_run_version(screen):
    """The agy version Tether captured this "Run this command?" on. "always deny for commands" under the question means
    the chooser after a denial (AGY_DENIED_COMMAND), also with changed rows. When the question scrolled off, the whole
    screen counts."""
    rows = ' '.join(screen.split()).rpartition(AGY_COMMAND_QUESTION)[2]
    return AGY_DENIED_VERSION if AGY_DENIED_WORDS.search(rows) else AGY_SHORT_VERSION


def agy_question_words(entry, screen):
    """B1360 r3 #3, B1415: the words of an agy chooser on a screen Tether cannot read otherwise, such as a question
    that wraps or scrolled off the pane: the refusal for that chooser, which names the version as on the chooser
    itself, or None."""
    words = ' '.join(screen.split())
    if AGY_MCP_WORDS.search(words):
        return AntigravityMcpKeyRefused(entry)
    if AGY_HOST_WORDS.search(words):
        return AntigravityHostKeyRefused(entry)  # before the file words: both choosers say "Yes, allow access"
    if AGY_RUN_WORDS.search(words):
        return AntigravityCommandKeyRefused(entry, agy_run_version(screen))
    if AGY_FILE_WORDS.search(words):
        return AntigravityFileKeyRefused(entry)
    return None


def refuse_agy_question_words(entry, screen):
    if refusal := agy_question_words(entry, screen):
        raise refusal


AGY_LIST_KEYS = ('Tether knows no Antigravity list that these keys answer, so it sent none. Open the terminal to '
                 'answer it.')
# Words of agy's MCP chooser and its 2-row command chooser, also when the question wraps or scrolls off the pane
# (B1360 r3 #3): the refusal then names agy 1.5.30, as on the chooser itself.
AGY_MCP_WORDS = re.compile(r'allow calling|calling this tool|allow tool call|deny tool call|always (?:allow|deny) tool',
                           re.IGNORECASE)
AGY_HOST_WORDS = re.compile(r'allow access to this url|always (?:allow|deny) access to', re.IGNORECASE)
AGY_RUN_WORDS = re.compile(r'run this command|yes, run command|no, cancel', re.IGNORECASE)
AGY_DENIED_WORDS = re.compile(r'always deny for commands', re.IGNORECASE)
AGY_FILE_WORDS = re.compile(r'allow creation of this file|accept this file edit|allow access to this file'
                            r'|yes, allow creation|no, deny creation|yes, accept this change|no, reject this change'
                            r'|yes, allow access|no, deny access', re.IGNORECASE)


def refuse_agy_list_keys(entry, run):
    """B1360 r3 #3: a menu or picker key (menu_choose, picker_choose) never reaches an Antigravity pane. Tether reads
    no agy list for those routes: agy's panels take their own keys (antigravity_panel, require_antigravity_key_screen),
    and its choosers answer only through the bound approval (respond_approval). Every agy numbered list in the
    fixtures is a chooser, so a list these routes could read on agy is a chooser in a form Tether does not know, such
    as a question that wraps or scrolled off the pane. This refuses before any key and names the agy version."""
    screen = prompt_actions.plain(capture(entry, run, styled=True))
    refuse_agy_question_screen(entry, screen)  # folder trust has its own card, as on the raw key route
    refuse_agy_question_words(entry, screen)
    raise AntigravityListKeyRefused(entry)


# File questions only Antigravity asks. They start a question only on an Antigravity pane: a Claude or Codex file name
# with these words, even one wrapped onto its own row, is part of that agent's own question (B1359 review r2 #3).
# Other agents give no card for agy's file choosers, as before B1359 (review r1 #1).
AGY_FILE_QUESTION = re.compile(r'Allow creation of|Accept this file edit', re.I)


def _agy_frame(lines, start, title):
    """The row of the full rule under an Antigravity chooser's title, above its question, or None. Diff rows are
    indented, so the first rule up from the question is the frame."""
    for at in range(start - 1, 0, -1):
        if re.fullmatch(r'─{10,}', lines[at].rstrip()):
            return at if lines[at - 1].rstrip() == title else None
    return None


def _agy_pane_width(lines, start):
    """The pane width: agy draws the rule above the chooser across the whole pane."""
    return next((_terminal_columns(lines[at].rstrip()) for at in range(start - 1, -1, -1)
                 if re.fullmatch(r'─{10,}', lines[at].rstrip())), None)


def _agy_footer(spec, row, width):
    """The set of "names tab Amend" values the footer row can have (None: the chooser has no such rule); empty for an
    unknown row. The row is a known footer, or exactly what a pane of this width shows of one that is wider (live: the
    command footer at 50 columns). A cut just after a blank leaves the row one column short of the edge, because the
    capture drops that blank (live: the command footer at 36 and 48 columns, B1544). A cut row counts only when every
    footer it can be names "tab Amend" the same way. agy 1.6.7 wraps a footer and never cuts one (_agy_unwrap_footer), so
    a cut row in its spelling refuses. A row wider than the pane is not agy's footer."""
    whole = {amend for text, amend in spec['footers']
             if row == text and (width is None or _terminal_columns(text) <= width)}
    if whole or spec.get('mcp'):
        return whole  # the MCP chooser takes its whole footer only: a cut one can hide a hint (B1360 r1 #3)
    if width is None or len(row) < len('  ↑/↓ Navigate'):
        return set()
    cut = {amend for text, amend in spec['footers']
           if text != text.lower() and _terminal_columns(text) > width and row == text[:width].rstrip()}
    return cut if len(cut) == 1 else set()


def _agy_wrap_footer(text, width):
    """The rows agy 1.6.7 draws for a chooser footer: it breaks between two hints, before the first hint that does not
    fit, and starts each row with 2 blanks (live, every width from 26 to 62 columns; fixtures/antigravity_1.6.7_narrow).
    None when one hint alone is wider than the pane: agy cuts that one, so it refuses."""
    rows = []
    for hint in text.strip().split(' · '):
        if rows and _terminal_columns(f'{rows[-1]} · {hint}') <= width:
            rows[-1] += f' · {hint}'
        else:
            rows.append(f'  {hint}')
    return rows if all(_terminal_columns(row) <= width for row in rows) else None


def _agy_footer_rows(text, width):
    """The rows agy draws for this whole chooser footer in a pane of this width, or None when it cuts the footer. agy
    1.6.6 and older wrap one footer only (AGY_DIFF_NO_ROWS)."""
    if width is None or _terminal_columns(text) <= width:
        return [text]
    if text == AGY_DIFF_NO_FOOTER:
        return AGY_DIFF_NO_ROWS
    return _agy_wrap_footer(text, width) if text == text.lower() else None


def _agy_unwrap_footer(lines, width, footers, at):
    """The lines with the chooser footer that agy put on two or more rows from line `at` as its one row, so fewer
    lines; or None when those rows are not there. Only that place counts: chat text above the chooser can show the
    same words."""
    shown = [line.rstrip() for line in lines]
    wrapped = [(rows, text) for text, _ in footers if len(rows := _agy_footer_rows(text, width) or []) > 1]
    wrapped.sort(key=lambda item: len(item[0]), reverse=True)  # a footer's rows can start with a shorter footer's rows
    return next(([*lines[:at], text, *lines[at + len(rows):]] for rows, text in wrapped
                 if shown[at:at + len(rows)] == rows), None)


def _agy_request(spec, request, width):
    """A file chooser's request, exactly: a blank row, the path row, the whole diff (a diff chooser) and a blank row.
    The path must be whole: no "…" and short of the pane's right edge, where agy cuts it with no mark (review r1 #3).
    The diff rows must be all the lines the path row counts: agy cuts a long diff to the pane (review r1 #2, #6)."""
    if len(request) < 3 or request[0] or request[-1] or width is None:
        return False
    head = spec['head'].fullmatch(request[1])
    if not head or '…' in head['path'] or any(_terminal_columns(line) >= width for line in request[1:-1]):
        return False
    rows = request[2:-1]
    if 'added' not in head.groupdict():
        return not rows
    signs = [match[1] if (match := AGY_DIFF_ROW.fullmatch(line)) else None for line in rows]
    added = int(head['added'] or 0)
    removed = int(head['removed'] or head['deleted'] or 0)
    return None not in signs and signs.count('+') == added and signs.count('-') == removed and len(signs) == added + removed


def _agy_command_request(lines, start):
    """The request above AGY_SHORT_COMMAND's question exactly as captured, or None: anything else is an unknown variant
    and stays read-only (B1391 r1 #4). The question starts at the left edge. Above it: the head row (in a narrow pane
    its two rows, AGY_SPLIT_HEAD), the command rows (the first indented 3 spaces, no blank or rule row) and one blank
    row. Above the head: a blank row under the rule, then at most a "Reason: ..." paragraph. Above the rule: the
    "Command" title, or the top of a short pane.
    `whole` (B1391 r1 #6): the title is on screen and the command takes one row. agy wraps a long command at the left
    edge and drops the space there, so Tether cannot prove a wrapped command row by row: it gets No only.
    `from`: the title row (or the rule). approval() keeps the rows from there to the end, without the choice cursor, as
    `_agy_short['rows']`: they must not change between the read that a key relies on and the key, so a new mode, footer
    or status refuses."""
    rows = [line.rstrip() for line in lines]
    if rows[start] != AGY_COMMAND_QUESTION or not start or rows[start - 1]:
        return None
    split = AGY_SPLIT_HEAD.get(_agy_pane_width(lines, start))
    at, head = next(((i, len(head)) for i in range(start - 2, -1, -1) for head in (split, (AGY_REQUEST_HEAD,))
                     if head and tuple(rows[i:i + len(head)]) == head), (None, 0))
    if at is None:
        return None
    block = rows[at + head:start - 1]
    if not block or not re.match(r'   \S', block[0]) or any(not row or RULE_LINE.match(row) for row in block):
        return None
    top = next((i for i in range(at - 1, -1, -1) if re.fullmatch(r'─{10,}', rows[i])), None)
    if top is None:
        return None
    titled = top > 0 and rows[top - 1] == AGY_SHORT_COMMAND['title']
    above = rows[top + 1:at]
    said = [row for row in above if row]
    if (not titled and top != 0 or above[:1] != [''] or '' in above[1:]
            or said and not said[0].startswith('Reason: ') or AGY_REQUEST_HEAD in said):
        return None
    return {'command': ' '.join([block[0][3:], *block[1:]]), 'whole': titled and len(block) == 1,
            'block': tuple(block) if titled else None,
            'reason': ' '.join(said) or None, 'begin': top + 1, 'from': top - 1 if titled else top}


def _agy_rows_are(block, command):
    """B1382: True when the command rows of a 4-row or 6-row chooser show all of `command` and nothing else. A row with
    3 spaces always starts the next line of the command, and the line before it must be used up. Any other row is the
    wrapped rest of the line: it starts at the left edge, after at most one space that agy dropped."""
    lines, at, pos = command.split('\n'), -1, 0
    for row in block:
        if row.startswith('   '):
            if at >= 0 and pos != len(lines[at]):
                return False
            at, pos, row = at + 1, 0, row[3:]
            if at == len(lines):
                return False
        elif row.startswith(' '):
            return False
        elif lines[at][pos:pos + 1] == ' ' and not lines[at].startswith(row, pos):
            pos += 1
        if not lines[at].startswith(row, pos):
            return False
        pos += len(row)
    return at == len(lines) - 1 and pos == len(lines[at])


def agy_bind_call(pending, snapshot):
    """B1360 r3 #1 and #4: the id of agy's 2-row command chooser or its MCP chooser names the transcript record agy
    waits on (read_last_record's anchor), from the same read as the Approve or Allow proof. The next call draws the
    same screen but writes a new record, so a card or a Deny for the first call refuses on the second. When the
    transcript cannot be read (a pending conversation, another conversation's lock, agy writing), the id names the
    screen only: Deny and No stay allowed there, as the safe answer, and the card says so (AGY_MCP_UNCONFIRMED)."""
    if snapshot is None:
        return pending
    return dict(pending, id=hashlib.sha256(f"{pending['id']}\0{snapshot['anchor']}".encode()).hexdigest())


def agy_confirm_command(entry, pending):
    """B1391: AGY_SHORT_COMMAND gets its Approve target here, never from the screen alone. The card must show the whole
    command (_agy_command_request `whole`), and the command must be the one run_command call agy waits on
    (antigravity.pending_command) in the transcript of the conversation this agy process holds the lock of now
    (antigravity.owned_transcript, r1 #2), with no character the card cannot show. Otherwise the card offers No only.
    A caller that sends a key reads the screen again after this check (respond_approval, r1 #1).
    The proof and the card's id come from one read of the transcript (agy_bind_call, B1360 r3 #1)."""
    if (pending or {}).get('_agy_mcp'):
        return agy_confirm_mcp(entry, pending)
    run = (pending or {}).get('_agy_run')
    if run and pending['actionable']:
        snapshot = antigravity.pending_snapshot(entry)
        pending = agy_bind_call(pending, snapshot)
        command = antigravity.pending_command(snapshot)
        if (not run['block'] or command is None or _unshown(command.replace('\n', ''))
                or not _agy_rows_are(run['block'], command)):
            return pending
        reason = run['reason'] + '\n\n' if run['reason'] else ''
        return dict(pending, text=f'{reason}{AGY_REQUEST_HEAD}\n{command}', _once=0,
                    answers=dict(pending['answers'], approve=pending['_numbers'][0]))
    short = (pending or {}).get('_agy_short')
    if not short or not pending['actionable']:
        return pending
    snapshot = antigravity.pending_snapshot(entry)
    pending = agy_bind_call(pending, snapshot)
    command = antigravity.pending_command(snapshot) if short['whole'] else None
    if command is None or command != short['command'] or any(unicodedata.category(c) in ('Cc', 'Cf') for c in command):
        return pending
    return dict(pending, _once=0, answers=dict(pending['answers'], approve=pending['_numbers'][0]))


def _unshown(text):
    """True when the text holds a character a card cannot show as it is: a control, format (bidi overrides and
    isolates, zero-width characters), surrogate, private-use or unassigned character (B1360 r1 #6)."""
    return any(unicodedata.category(c)[0] == 'C' for c in text)


def agy_confirm_mcp(entry, pending):
    """B1360 r1 #1: the MCP chooser gets its Allow target here, as AGY_SHORT_COMMAND gets Approve: never from the
    screen alone. The tool on the card must be the one call_mcp_tool call agy waits on (antigravity.pending_mcp_call)
    in the transcript of the conversation this agy process holds the lock of now (antigravity.owned_transcript). The
    card's name has no character it cannot show (_agy_mcp_rows), so the exact match holds the transcript's names to
    that too. A pending conversation, another conversation's transcript or none: Deny only.
    A caller that sends a key reads the screen and this proof again right before it (respond_approval).
    The proof and the card's id come from one read of the transcript (agy_bind_call, B1360 r3 #1).
    The URL chooser (B1532) names only a host, so its proof is the `url` argument of that one call: the URL must be on
    the host agy shows (_agy_url_has_host), and the card then shows the tool and the URL."""
    tool = pending.get('_agy_mcp_tool')
    if not tool or not pending['actionable'] or not pending['_agy_chooser']:
        return pending
    snapshot = antigravity.pending_snapshot(entry)
    pending = agy_bind_call(pending, snapshot)
    call = antigravity.pending_mcp_call(snapshot)
    if not call or '/' in call[0]:
        return pending
    name, text = f'{call[0]}/{call[1]}', pending['text']
    if pending['_agy_chooser'] == AGY_HOST_QUESTION:
        url = antigravity.pending_mcp_url(snapshot)
        if not url or _unshown(name) or not _agy_url_has_host(url, tool):
            return pending
        shown = url if len(url) <= AGY_URL_SHOWN else url[:AGY_URL_SHOWN] + '…'
        # The site first: a long subdomain could fill the part of the URL that the card shows.
        text = f'MCP tool: {name}\nSite: {tool}\nURL: {shown}\n{AGY_HOST_QUESTION}'
    elif name != tool:
        return pending
    return dict(pending, text=text, _once=0, answers=dict(pending['answers'], approve=pending['_numbers'][0]))


def _agy_url_has_host(url, shown):
    """B1532: True when `shown`, the host on agy's URL chooser, names the host of `url`. agy 1.5.32 shows the registrable
    domain without the port ("example.com" for https://www.example.com:8443/), an IP address or localhost with its port,
    and an internationalized name in its xn-- form. A URL that a browser could read another way than Tether (a
    backslash, a blank, a user name, a character the card cannot show) is never a match."""
    if _unshown(url) or re.search(r'[\s\\]', url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').encode('idna').decode()
        port = parts.port
    except ValueError:  # UnicodeError too
        return False
    if parts.scheme not in ('http', 'https') or '@' in parts.netloc or not re.fullmatch(r'[a-z0-9._-]+', host):
        return False
    return shown in (host, f'{host}:{port}') or '.' in shown and host.endswith('.' + shown)


def _agy_chooser(spec, frame, lines, start, question_end, choices, options, selected, last):
    """An Antigravity chooser exactly as captured: the one-line question, then its rows in their order, each starting
    "> N. " or "  N. ". The command chooser's rows 2 and 3 may wrap, and any row of the choosers with standing "always
    deny" rows ('mcp', 'denied') as agy wraps it (_agy_rows_wrap); other rows take one line. A file chooser also needs
    its frame and request (_agy_request). A blank line, the footer, the optional known row, the "esc to cancel" row with
    only the model status after it, and only blank lines follow. Anything else is unknown, so the one-time label never
    gets an Approve target."""
    rows = spec['rows']
    if (question_end != start + 1 or len(options) != len(rows)
            or any(choice[0] != start + 1 + at for at, choice in enumerate(choices[:2]))):
        return False
    matches = [pattern.fullmatch(option['text']) for pattern, option in zip(rows, options)]
    if not all(matches) or len({match[1] for match in matches if match.groups()}) > 1:
        return False  # the standing rows must all name the same command, tool or host
    if not all(re.match(rf'(?:> |  ){number}\. \S', lines[choice[0]]) for number, choice in enumerate(choices, 1)):
        return False
    if spec.get('mcp') and not _agy_mcp_rows(spec, frame, lines, start, choices, matches, last):
        return False
    width = _agy_pane_width(lines, start)
    if spec.get('denied') and not (lines[start].rstrip() == AGY_COMMAND_QUESTION
                                   and _agy_rows_wrap(lines, choices, last, width)):
        return False
    if (spec['title'] and not spec.get('short')
            and not (frame and _agy_request(spec, [line.rstrip() for line in lines[frame + 1:start]], width))):
        return False
    tail = [line.rstrip() for line in lines[last if spec.get('mcp') or spec.get('denied') else choices[-1][0] + 1:]]
    unwrapped = _agy_unwrap_footer(tail, width, spec['footers'], 1)
    tail = unwrapped or tail
    if spec['extra'] and len(tail) > 2 and spec['extra'].fullmatch(tail[2]):
        del tail[2]
    if len(tail) < 3 or tail[0] or any(tail[3:]):
        return False
    amend = _agy_footer(spec, tail[1], None if unwrapped else width)
    if amend not in ({None}, {selected == len(rows) - 1}):
        return False
    # The last row: "esc to cancel" alone, or with a known status (mode, model, effort, task count) that ends at the
    # pane's right edge, as in every capture. Other right-aligned text refuses (B1359 review r1 #2, r2 #1 and #2).
    # agy 1.6.0 adds AGY_NEEDS_YOU at that edge.
    end = tail[2]
    return end == AGY_BUSY_HINT or _terminal_columns(end) == width and (_antigravity_menu_footer(end)
                                                                        or _agy_needs_you_footer(end, width))


def _agy_mcp_rows(spec, frame, lines, start, choices, matches, last):
    """The rules of the MCP chooser (B1360) and the URL chooser (B1532): the question at the left edge; the request row
    names the tool or host with only characters a card can show (r1 #6); rows 2, 3, 5 and 6 name it too. The rows
    wrap as agy wraps them (_agy_rows_wrap)."""
    width = _agy_pane_width(lines, start)
    if AGY_CHOOSERS.get(lines[start].rstrip()) is not spec or not frame or width is None:
        return False
    head = spec['head'].fullmatch(lines[frame + 2].rstrip())
    if not head or _unshown(head['path']):
        return False
    return (_agy_rows_wrap(lines, choices, last, width)
            and all(match[1] == head['path'] for match in matches if match.groups()))


def _agy_rows_wrap(lines, choices, last, width):
    """No row is wider than the pane. A row may wrap only as agy wraps it (live, 50 columns): each wrapped line starts
    at the left edge, and its first word would not fit on the line above (B1360 r1 #3). agy fills the first line to the
    pane's edge and each wrapped line to 2 columns before it (every wrapped row of 163 captures, 30 to 60 columns,
    1.5.25 to 1.6.4; B1544). Any other split refuses: a split in the middle of a word joins with a space, so the row or
    the name does not match."""
    if width is None:
        return False
    ends = [choice[0] for choice in choices[1:]] + [last]
    for choice, end in zip(choices, ends):
        if _terminal_columns(lines[choice[0]].rstrip()) > width:
            return False
        for at in range(choice[0] + 1, end):
            part = lines[at].rstrip()
            above = width if at == choice[0] + 1 else width - 2
            if (not re.match(r'\S', part) or _terminal_columns(part) > width - 2
                    or _terminal_columns(lines[at - 1].rstrip()) + 1 + _terminal_columns(part.split()[0]) <= above):
                return False
    return True


def approval(screen, claude=False, *, show_unknown=False, agent=None):
    # Expose the native chooser; every submitted choice requires an explicit
    # user selection tied to this exact request. Never auto-accept a default.
    claude = claude or show_unknown
    lines = ANSI_SGR.sub('', screen).splitlines()
    questions = []
    for i, line in enumerate(lines):
        if not line.strip() or RULE_LINE.match(line) or NUMBERED_ITEM.match(line):
            continue
        paragraph = []
        for row in lines[i:i + 8]:
            if not row.strip() or RULE_LINE.match(row) or NUMBERED_ITEM.match(row):
                break
            paragraph.append(re.sub(r'^\s*[│┃╭╰┌└]\s*', '', row))
        question = joined_lines(paragraph)
        if APPROVAL_QUESTION.search(question) or agent == 'antigravity' and (AGY_FILE_QUESTION.match(question)
                                                                             or question == AGY_MCP_QUESTION):
            questions.append((i, question, i + len(paragraph)))
    if not questions:
        return None
    start, question, question_end = questions[-1]
    trust = bool(re.search(r'Quick safety check|^Trust this repository|trust.*(?:folder|directory|project)|(?:folder|directory|project).*trust',
                           question, re.I))
    plan = claude and bool(CLAUDE_PLAN_QUESTION.fullmatch(question))
    choices = []
    choice_numbers = []
    columns = []
    first_row = question_end if claude else start + 1
    for i, line in enumerate(lines[first_row:], first_row):
        match = APPROVAL_CHOICE_ROW.match(line)
        if match:
            choices.append((i, bool(match[1]), match[3]))
            choice_numbers.append(int(match[2]))
            columns.append(match.start(3))
        elif trust and (match := TRUST_CHOICE_ROW.match(line)):  # capitalised, and not a wrapped question line
            choices.append((i, bool(match[1]), match[2]))
            choice_numbers.append(len(choices))
            columns.append(match.start(2))
    reject = reject_index(c[2] for c in choices)
    if not choices or (reject is None and not (
            claude and (plan or CLAUDE_PERMISSION_QUESTION.fullmatch(question)
                        and one_time_index(choice[2] for choice in choices) is not None))):
        return None
    selected = next((i for i, c in enumerate(choices) if c[1]), None)
    # Fingerprint includes the visible tool request, independent of cursor position.
    preceding = [i for i in range(start) if re.search(r'^\s*(?:Requesting permission for:|Command|\$ )', lines[i])]
    # Claude draws its dialog under a full rule: start there, so chat history above the dialog stays out of the card.
    tops = [i for i in range(0 if claude else max(0, start - 15), start)
            if re.match(r'^\s*\u2500{10,}\s*$', lines[i])]
    begin = preceding[-1] if preceding else tops[-1] + 1 if tops else max(0, start - 15)
    agy_question = lines[start].strip()
    agy = AGY_CHOOSERS.get(agy_question) if agent == 'antigravity' and not claude else None
    if agy_question == AGY_COMMAND_QUESTION and agy and len(choices) == 2:
        agy = AGY_SHORT_COMMAND
    if agy_question == AGY_COMMAND_QUESTION and agy and len(choices) == len(AGY_DENIED_COMMAND['rows']):
        agy = AGY_DENIED_COMMAND
    # A "Run this command?" with fewer rows than the 4-row chooser of agy 1.5.29 and older, known or not, is the
    # 1.5.30 family: its refusals name agy 1.5.30, and it takes no raw key (B1391 r1 #3, #7). A changed 4-row chooser
    # (one with an extra row) keeps the agy_screen_changed note.
    run_question = agent == 'antigravity' and not claude and agy_question == AGY_COMMAND_QUESTION and len(choices) < 4
    # agy's "Allow calling this tool?" (B1360) or "Allow access to this URL?" (B1532), known or not: Tether answers
    # Allow once and Deny only, on the chooser exactly as captured; it takes no raw key.
    mcp_question = bool(agy and agy.get('mcp'))
    frame = _agy_frame(lines, start, agy['title']) if agy and agy['title'] else None
    if frame:
        begin = frame + 1  # agy keeps a long diff's frame and path on top, more than 15 rows up (B1359)
    short = _agy_command_request(lines, start) if agy is AGY_SHORT_COMMAND else None
    run_rows = None
    run_chooser = bool(agy_question == AGY_COMMAND_QUESTION and agy and agy is not AGY_SHORT_COMMAND and not mcp_question)
    if run_chooser:
        request = _agy_command_request(lines, start)
        if request:
            run_rows = {'block': request['block'], 'reason': request['reason']}
            begin = request['begin']
    if short:
        begin = short['begin']  # the reason and the whole command: a wrapped row may start with "Command" or "$ "
    complete = True
    trust_title = trust_paths = None
    if claude:
        begin, complete = claude_approval_request(lines, start, tops, plan)
        width = max((_terminal_columns(line.rstrip()) for line in lines[max(0, begin - 1):start]
                     if re.fullmatch(r'\s*[─╌]{10,}\s*', line)), default=0)
        if not trust and any(line.strip() for line in lines[question_end:choices[0][0]]):
            complete = False
        # The title at the top decides, not the last question: a path or a new warning below it can read as one.
        body = lines[tops[-1] + 1 if tops else begin:choices[0][0]]
        trust_title = claude_card_title(body)
        unnumbered = trust and not any(NUMBERED_ITEM.match(lines[choice[0]]) for choice in choices)
        older = trust_title.startswith('Accessing workspace:') or 'Quick safety check' in question
        if {question, trust_title} & set(CLAUDE_TRUST_CARDS) or unnumbered and not older:
            trust_paths = claude_trust_request(body, trust_title, width) if tops else None
            complete = bool(trust_paths)
    # The card shows the request, not the dialog frame: drop rule lines and the generic question (the card title says it).
    shown = [line for line in lines[begin:choices[0][0]] if not DIALOG_FRAME.match(line)]
    text = re.sub(r'\n{3,}', '\n\n', '\n'.join(shown)).strip()
    if short:
        text = (short['reason'] + '\n\n' if short['reason'] else '') + f"{AGY_REQUEST_HEAD}\n{short['command']}"
    options = []
    numbers = []
    gap = False
    last = choices[-1][0] + 1
    for index, (line, _, label) in enumerate(choices):
        number = choice_numbers[index]
        numbers.append(number)
        end = choices[index + 1][0] if index + 1 < len(choices) else len(lines)
        continuation = []
        for at in range(line + 1, end):
            part = lines[at]
            if claude:
                if (plan and label == 'Tell Claude what to change' and at == line + 1
                        and part.strip() == 'shift+tab to approve with this feedback'
                        and len(part) - len(part.lstrip(' ')) == columns[index]):
                    if index == len(choices) - 1:
                        last = at + 1
                    continue
                if (width and part.strip() and len(part) - len(part.lstrip(' ')) == columns[index]
                        and not DIALOG_FRAME.match(part)
                        # Claude leaves a column at the right edge. The next word must need the wrap.
                        and _terminal_columns(lines[at - 1].rstrip()) + 1 + _terminal_columns(part.split()[0]) >= width):
                    continuation.append(part.strip())
                    if index == len(choices) - 1:
                        last = at + 1
                    continue
                if index + 1 < len(choices):
                    complete = False  # A foreign row (including a new frame) interrupts the choice list.
                break
            if not part.strip() or RULE_LINE.match(part) or INPUT_HINT.search(part) or re.match(r'^\s*(?:Enter|Esc)\b', part, re.I):
                if index + 1 < len(choices):
                    gap = True  # Rows between two choices were left out of the options.
                break
            continuation.append(part.strip())
            if index == len(choices) - 1:
                last = at + 1
        options.append({'id': number, 'text': ' '.join([label.rstrip() if claude else label, *continuation])})
    if any(re.match(r'^\s*[>❯›](?:\s|$)', line) and not NUMBERED_ITEM.match(line)
           or CHAT_LINE.match(line) for line in lines[last:]):
        return None  # a new input box or agent response makes the old chooser history
    if claude:
        footer = '\n'.join(row.strip() for row in lines[last:]).strip().splitlines()
        if len(footer) > 1 and CLAUDE_CLOSING_RULE.fullmatch(footer[-1]):
            # A named session closes the dialog with a rule that carries the name ("──── my-task ─", Claude Code 2.1.337).
            footer = '\n'.join(footer[:-1]).strip().splitlines()
        # Claude Code 2.1.346 writes the key hints in lower case and may lead with Tab ("tab to amend · esc to cancel").
        # A row whose every hint is a known approval hint is read in the case earlier versions used; any other row stays
        # as it is, so a cut or foreign lower-case footer is still refused below.
        footer = [_known_claude_hints(row) or row for row in footer]
        if footer and (not (footer[0].startswith(('Enter to ', 'Esc to ', 'ctrl+g to edit in Vim'))
                            or footer[0] == 'Tab to amend · Esc to cancel')
                       or any(not row.startswith('· ') for row in footer[1:])):
            complete = False  # Newer content is not part of the chooser's single footer block.
    # Only a complete, known one-time label can back the legacy "approve once"
    # action. A cut "Yes, and don't ask again" must never become an implicit Yes.
    # Antigravity's one-time rows count only in their own chooser, matched row for row (B967 review 3, B1359).
    # A command chooser whose request does not parse is an unknown screen: no answer at all (B1382).
    agy_chooser = (agy_question if agy and not gap and (short or agy is not AGY_SHORT_COMMAND) and (run_rows or not run_chooser)
                   and _agy_chooser(agy, frame, lines, start, question_end, choices, options, selected, last)
                   else None)
    agy_command = agy_chooser == AGY_COMMAND_QUESTION
    # Only the folder-trust prompt's own shape skips the request anchor (B679): every row unnumbered and a fixed
    # trust option. The question names files the agent chose, so its words alone never decide this.
    trust_card = bool(trust and (claude or not any(NUMBERED_ITEM.match(lines[c[0]]) for c in choices)) and any(
        re.match(r'(?:Yes, I trust this (?:folder|repository)|Trust)\b', c[2]) for c in choices))
    if trust_title in CLAUDE_TRUST_CARDS and (
            {option['text'] for option in options} != {'No, exit', CLAUDE_TRUST_CARDS[trust_title]}):
        complete = False  # the Yes row must trust exactly what the title names
    if trust_card and claude and footer and footer[0] == 'Tab to amend · Esc to cancel':
        complete = False  # 2.1.346 leads only a permission footer with Tab; the trust card has "enter to confirm"
    # On an Antigravity pane only a chooser in AGY_CHOOSERS takes keys; the trust card goes to the terminal
    # (require_antigravity_key_screen).
    if agent == 'antigravity' and not agy_chooser and not trust_card:
        complete = False  # a chooser Tether has not seen stays read-only: Open the terminal (B1359)
    # The 2-row command chooser and the MCP chooser get their one-time row from agy_confirm_command only (B1391,
    # B1360 r1 #1): the screen alone does not prove which call row 1 answers.
    once = None if mcp_question else one_time_index(
        (option['text'] for option in options),
        agy_once=options[0]['text'] if agy_chooser and agy_question != AGY_COMMAND_QUESTION else None)
    mcp_tool = agy['head'].fullmatch(lines[frame + 2].rstrip())['path'] if mcp_question and agy_chooser else None
    if mcp_tool:
        text = f"{'Site' if agy_question == AGY_HOST_QUESTION else 'MCP tool'}: {mcp_tool}\n\n{agy_question}"
    # The rows a 1.5.30 chooser's id binds: from the title (or the rule of a short pane) to the status row, without
    # the cursor mark.
    bound_from = short['from'] if short else frame - 1 if mcp_question and agy_chooser else None
    short_rows = None
    if bound_from is not None:
        rows = [line.rstrip() for line in lines]
        while rows and not rows[-1]:
            rows.pop()
        marks = {choice[0] for choice in choices}
        short_rows = tuple('  ' + row[2:] if at in marks else row for at, row in enumerate(rows) if at >= bound_from)
    # Trailing spaces depend on the capture: `capture-pane -e` keeps one at a style boundary, `-p` drops it (B679).
    full_text = '\n'.join(line.rstrip() for line in lines[begin:last]).strip()
    canonical = re.sub(r'(?m)^\s*[>❯›]?\s*(\d+)\.\s+', r'\1. ', full_text)
    if trust:
        canonical = re.sub(r'(?m)^[ \t]*[>❯›]?[ \t]*((?:Yes|No|Trust|Don.t trust|Do not trust|Exit)\b[^?\n]*)$', r'\1', full_text)
    # Claude Code counts down before it blocks a request in an unattended session ("... block this request in 0:57, ...").
    # The time changes each second, so it stays out of the id: otherwise every tap would find a "changed" approval.
    canonical = COUNTDOWN.sub(r'\1-', canonical)
    if short_rows is not None:
        # agy's 2-row command chooser and its MCP chooser: the id binds every row from the title to the status row with
        # its mode (the question, the rows, the footer), all but the cursor. A mode change after the card was shown
        # refuses (B1391 r2 #2, B1360).
        canonical = ('agy-run-question\n' if short else 'agy-mcp\n') + '\n'.join(short_rows)
    return {'id': hashlib.sha256(canonical.encode()).hexdigest(), 'text': text,
            **({'_footer': ' '.join(footer), '_plan': plan} if claude else {}),
            'actionable': complete and sum(c[1] for c in choices) == 1 and numbers == list(range(1, len(numbers) + 1)),
            'options': options,
            '_numbers': numbers,
            '_selected': selected, '_once': once,
            '_reject': reject, '_agy_command': agy_command, '_agy_chooser': agy_chooser,
            # A file chooser's request is the path and its diff rows: the card keeps them as rows.
            '_agy_file': bool(agy and agy['title'] and agy is not AGY_SHORT_COMMAND and not agy.get('mcp')),
            '_agy_short': {'command': short['command'], 'whole': short['whole'], 'rows': short_rows} if short else None,
            '_agy_run_question': run_question,
            '_agy_run': run_rows if agy_chooser else None,  # the 4-row and 6-row command choosers (B1382)
            '_agy_denied': agy is AGY_DENIED_COMMAND,
            '_agy_mcp': mcp_question, '_agy_mcp_tool': mcp_tool,  # the request row: the tool, or the host
            # The line of each row's cursor mark, for the redraw rule in respond_approval (B1360 r3 #2): every agy
            # card has it, the folder-trust card too (B1415 r1 #4).
            '_agy_rows_at': tuple(choice[0] for choice in choices) if agent == 'antigravity' else None,
            # One of agy's choosers by its question, in a form Tether knows or not: it takes no raw key (B1415).
            '_agy_question': agy_question if agy else None,
            # The page shows this card's text whole wherever it offers Yes, and offers no quick Approve where it cannot
            # (a notification, the Inbox, a call, Live voice) (B1391 r1 #5, B1360).
            **({'showWhole': True} if run_question or mcp_question else {}),
            # The option numbers that "approve" and "reject" answer with. A notification offers Approve and Deny only
            # when both are set (push.quick_approval), so a button never asks for a row the server cannot find.
            'answers': {'approve': None if once is None else numbers[once],
                        'reject': None if reject is None else numbers[reject]},
            '_trust': trust_card, '_trust_paths': trust_paths}


def antigravity_approval(screen):
    return approval(screen, agent='antigravity')


def claude_approval_request(lines, question, tops, plan):
    # Read only this dialog's request. A plan can place a second rule immediately above its question;
    # the preceding plan title and body still belong to that chooser.
    begin = tops[-1] + 1 if tops else max(0, question - 15)
    if plan and not any(line.strip() for line in lines[begin:question]):
        previous_frame = tops[-2] if len(tops) > 1 else -1
        title = next((i for i in range(begin - 1, previous_frame, -1)
                      if lines[i].strip() in ("Here is Claude's plan:", 'Ready to code?')), None)
        if title is not None:
            begin = title
    if not tops:
        # Older, unframed choosers have a title or a visible command immediately above the question.
        begin = next((i for i in range(question - 1, begin - 1, -1)
                      if CLAUDE_APPROVAL_TITLE.fullmatch(lines[i])
                      or re.match(r'^\s*(?:Command(?:\s|:)|\$ |Requesting permission for:\s*\S)', lines[i])), question)
    if any(CHAT_LINE.match(line) or re.match(r'^\s*[>❯›](?:\s|$)', line) for line in lines[begin:question]):
        return begin, False
    return begin, any(line.strip() and not DIALOG_FRAME.match(line) and not RULE_LINE.match(line)
                      and not CLAUDE_APPROVAL_TITLE.fullmatch(line) for line in lines[begin:question])


def claude_card_title(rows):
    """The first paragraph under the dialog's rule, joined."""
    title = []
    for row in rows:
        if row.strip():
            title.append(row)
        elif title:
            break
    return joined_lines(title)


def claude_trust_request(rows, title, width):
    """The paths on the 2.1.353 trust card when the rows between the rule and the first choice are exactly that card:
    the title, the path (a repository card may add "Opened from PATH"), then the known warning. When a path wraps,
    Claude draws "│ " before every path row, and the row above must have had no room for the next word. A card with any
    other row gives None and stays read-only. Each path comes back without whitespace, because a wrap can stand for a
    space or for nothing; trust_folder_ok compares it with the pane's folder."""
    blocks = [[]]
    for row in rows:
        if row.strip():
            blocks[-1].append(row)
        elif blocks[-1]:
            blocks.append([])
    blocks = [block for block in blocks if block]
    if not width or title not in CLAUDE_TRUST_CARDS or len(blocks) != 3 or joined_lines(blocks[0]) != title:
        return None
    gutter = blocks[1][0].startswith(' │ ')
    path = [row.rstrip() for row in blocks[1]]
    if any(row.startswith(' │ ') != gutter or not row.startswith(' ') for row in path):
        return None
    texts = [row[3 if gutter else 1:] for row in path]
    opened = 0
    for at in range(1, len(path)):
        # "Opened from" stands alone on its row when the path after it does not fit; the next row is then checked.
        place = ' '.join(texts[at:at + 2]) if texts[at] == 'Opened from' else texts[at]
        if place.startswith(('Opened from /', 'Opened from ~')) and 'repository' in title and not opened:
            opened = at
        elif not gutter or _terminal_columns(path[at - 1]) + 1 + _terminal_columns(texts[at].split()[0]) < width:
            return None
    if not texts[0].startswith(('/', '~')) or not CLAUDE_TRUST_BODY.fullmatch(joined_lines(blocks[2])):
        return None
    if not opened:
        return [''.join(''.join(texts).split())]
    after = ''.join(''.join(texts[opened:]).split()).removeprefix('Openedfrom')
    return [''.join(''.join(texts[:opened]).split()), after]


def trust_folder_ok(entry, card):
    """Whether the paths on a trust card name the pane's folder. A row Tether does not know below a full-width path row
    reads as more path (B1566), and only the folder itself tells them apart. Claude Code 2.1.358 shows the folder or
    the repository that holds it. From a linked worktree outside it, it shows the main repository (a bare repository
    for its worktrees) and "Opened from" the folder."""
    shown = card.get('_trust_paths')
    if not shown:
        return True
    cwd = entry.get('cwd') or ''
    if not os.path.isabs(cwd):
        return False
    folder = Path(cwd)
    holders = [folder, *folder.parents]
    if len(shown) == 2:
        if shown[1] != ''.join(str(folder).split()):
            return False
        holders.append(_main_repository(folder))
    return shown[0] in {''.join(str(path).split()) for path in holders if path}


def _main_repository(folder):
    """The repository of the linked worktree that holds folder, else None. The folder is not trusted yet, so read Git's
    link files with project_launch's bounded reader and accept only a worktree the repository links back to."""
    from project_launch import _canon, _gitdir, _join, _read
    dot_git = next((top / '.git' for top in (folder, *folder.parents) if os.path.lexists(top / '.git')), None)
    if not dot_git or not (git_dir := _gitdir(dot_git)) or not (real := _canon(git_dir)):
        return None
    real = Path(real)
    common = real.parent.parent
    back, commondir = _read(real / 'gitdir'), _read(real / 'commondir')
    if (real.parent.name != 'worktrees' or not back or not commondir or not (common / 'HEAD').is_file()
            or _canon(_join(real, back)) != _canon(dot_git) or _canon(_join(real, commondir)) != str(common)):
        return None
    return common.parent if common.name == '.git' else common


PLAN_MENU_OPTION = detection_rules.pattern('claude', 'PLAN_MENU_OPTION')


def plan_menu(pending):
    """Recognize the exit-plan chooser without mistaking a command approval for a plan."""
    options = (pending or {}).get('options') or []
    return (any(PLAN_MENU_OPTION.search(option['text']) for option in options)
            and any(re.match(r'Yes\b', option['text'], re.I) for option in options))


ATTENTION_DELAY = 3
ATTENTION_GRACE = 10
_attention_seen = {}
_attention_lock = threading.Lock()
NUMBERED_ITEM = detection_rules.pattern('common', 'NUMBERED_ITEM')
CURSOR_ITEM = detection_rules.pattern('common', 'CURSOR_ITEM')
# Chat output that an open menu never has below its cursor row: an agent line (● Checking…), the working spinner, a tool result.
CHAT_LINE = detection_rules.pattern('common', 'CHAT_LINE')
KEY_HINT_FOOTER = detection_rules.pattern('common', 'KEY_HINT_FOOTER')


def key_hint_footer(tail):
    """Rows 2.. of the menu's key-hint footer when a narrow pane wraps it ("Esc to cancel" / "· Tab to amend").
    Only the last paragraph counts, at one indent, with no numbered row, and only when its joined text is a whole
    footer of key hints. Anything else returns no rows, so a "·" row stays chat."""
    end = len(tail)
    while end and not tail[end - 1].strip():
        end -= 1
    start = end
    while start and tail[start - 1].strip():
        start -= 1
    if end - start < 2 or CHAT_LINE.match(tail[start]):
        return set()
    paragraph = tail[start:end]
    indent = len(tail[start]) - len(tail[start].lstrip(' '))
    if any(len(row) - len(row.lstrip(' ')) != indent or NUMBERED_ITEM.match(row) or CURSOR_ITEM.match(row)
           for row in paragraph):
        return set()
    if not KEY_HINT_FOOTER.fullmatch(' '.join(joined_lines(paragraph).split())):
        return set()
    return {i for i in range(start + 1, end) if tail[i].lstrip().startswith('· ')}


def cursor_in_menu(tail, marker):
    """True when a numbered row with a cursor is part of an open menu. A sent message that starts with a number
    ("❯ 1. Do what is compliant") looks the same in the chat history, but the chat goes on below it: agent lines,
    the spinner, or the empty input box. Below a real cursor row there are only options, details and key hints."""
    rows = [i for i, line in enumerate(tail) if CURSOR_ITEM.match(line)]
    if not rows:
        return False
    footer_rows = key_hint_footer(tail)
    # A long option wraps in a narrow pane, and a wrapped line can start with "·" ("· API usage billing"). It sits at
    # or right of the option text. Agent lines and the spinner start left of it.
    label = re.match(r'^\s*[>❯›]\s*\d+[.)]\s+', tail[rows[-1]]).end()
    for index, line in enumerate(tail[rows[-1] + 1:], rows[-1] + 1):
        if index not in footer_rows and CHAT_LINE.match(line) and len(line) - len(line.lstrip()) < label:
            return False
        if marker and line.startswith(marker) and not NUMBERED_ITEM.match(line):
            return False  # the input box: "❯ " with or without typed text
    return True
# Claude's /usage, /status, /config and /stats share one Settings dialog. /usage grows past a short pane once its scan ends,
# and then its "Esc to cancel" footer is off screen: the tab row at its top still shows it.
SETTINGS_TABS = detection_rules.pattern('claude', 'SETTINGS_TABS')
INPUT_HINT = detection_rules.pattern('common', 'INPUT_HINT')


RULE_LINE = detection_rules.pattern('common', 'RULE_LINE')
CLAUDE_NAMED_RULE = detection_rules.pattern('claude', 'INPUT_NAMED_RULE')
PICKER_CURSOR = detection_rules.pattern('common', 'PICKER_CURSOR', groups=1)
PICKER_MORE = detection_rules.pattern('common', 'PICKER_MORE', groups=2)
PICKER_HINT = detection_rules.pattern('common', 'PICKER_HINT')


PICKER_HINT_START = detection_rules.pattern('common', 'PICKER_HINT_START')
PANEL_ROWS = 30  # how far above its list a picker panel's own rule may be


def cursor_picker(screen, *, rows_below=False):
    """Read an unnumbered cursor picker, bounded by its header and Enter/Esc footer. Its footer ends the screen: in every
    capture nothing follows it, so a row below means the picker is history and its keys are not live (B1319 review).
    rows_below=True keeps the older, looser read for guards that only stay away from a picker that may be open."""
    lines = ANSI_SGR.sub('', screen).rstrip().splitlines()
    # A narrow pane can wrap the footer. Stop as soon as both key instructions appear.
    hint = None
    for index in range(len(lines) - 1, -1, -1):
        if not PICKER_HINT_START.match(lines[index]):
            continue
        for end in range(index + 1, min(index + 6, len(lines)) + 1):
            text = joined_lines(lines[index:end])
            if PICKER_HINT.search(text):
                hint = (index, end, text)
                break
        if hint:
            break
    if hint is None:
        return None
    index, end, hint_text = hint
    # An old picker in chat history must not hide the current input box or reply.
    if any(re.match(r'^\s*[❯›]', line) or CHAT_LINE.match(line) for line in lines[end:]):
        return None
    if not rows_below and any(line.strip() for line in lines[end:]):
        return None
    cursor = next((i for i in range(index - 1, -1, -1) if PICKER_CURSOR.match(lines[i])), None)
    if cursor is None or NUMBERED_ITEM.match(lines[cursor]):
        return None
    if any(CHAT_LINE.match(line) for line in lines[cursor + 1:index]):
        return None
    # Rows align with the cursor's label. A scroll count also marks the list's start.
    column = PICKER_CURSOR.match(lines[cursor]).start(1)
    first = cursor
    for i in range(cursor - 1, -1, -1):
        line = lines[i]
        if not line.strip():
            continue
        if PICKER_MORE.match(line):
            first = i
            break
        if RULE_LINE.match(line) or len(line) - len(line.lstrip()) < column:
            break
        first = i
    # The paragraph directly above the list is the panel header. Never take the
    # screen tail: it can include the conversation above this paragraph.
    top = first - 1
    while top >= 0 and not lines[top].strip():
        top -= 1
    bottom = top + 1
    while top >= 0 and lines[top].strip() and not RULE_LINE.match(lines[top]):
        top -= 1
    # A panel under its own rule can hold several paragraphs: the question first, a security note last ("Allow external
    # CLAUDE.md file imports?", Claude Code 2.1.325). Take them all when only blank and plain lines lie between.
    drawn = lambda line: line.strip() and RULE_LINE.match(line)  # RULE_LINE also matches a blank line
    rule = top
    while rule >= max(0, first - PANEL_ROWS) and not drawn(lines[rule]):
        if CHAT_LINE.match(lines[rule]) or re.match(r'^\s*[❯›]', lines[rule]):
            break
        rule -= 1
    if rule >= max(0, first - PANEL_ROWS) and drawn(lines[rule]):
        top = rule
    paragraphs = [[]]
    for line in lines[top + 1:bottom]:
        if line.strip():
            paragraphs[-1].append(line.strip())
        elif paragraphs[-1]:
            paragraphs.append([])
    header = [line for paragraph in paragraphs for line in paragraph]
    if not header or any(CHAT_LINE.match(line) or re.match(r'^[❯›]', line) for line in header):
        return None
    subtitle = '\n'.join(filter(None, [' '.join(paragraphs[0][1:])] + [' '.join(part) for part in paragraphs[1:] if part]))
    items, counts = [], {'↑': 0, '↓': 0}
    for line in lines[first:index]:
        if not line.strip() or RULE_LINE.match(line):
            continue
        if match := PICKER_MORE.match(line):
            counts[match[1]] = int(match[2])
        elif NUMBERED_ITEM.match(line):
            return None  # numbered menus keep their existing parser and response
        else:
            match = PICKER_CURSOR.match(line)
            items.append({'text': match[1].strip() if match else line.strip(), 'selected': bool(match)})
    if not items or sum(item['selected'] for item in items) != 1:
        return None
    return {'title': header[0], 'subtitle': subtitle, 'items': items,
            'more_above': counts['↑'], 'more_below': counts['↓'], 'hint': hint_text,
            'text': '\n'.join(lines[top + 1:end]).strip()}


def menu_window(lines, limit=80):
    """Extend the tail only when contiguous option rows connect it to a numbered cursor above it."""
    tail = lines[-30:]
    if any(CURSOR_ITEM.match(line) for line in tail):
        return tail
    tail_start = len(lines) - len(tail)
    cursor = next((i for i in range(tail_start - 1, max(0, len(lines) - limit) - 1, -1)
                   if CURSOR_ITEM.match(lines[i])), None)
    if cursor is None:
        return tail

    label = re.compile(r'^\s*[>❯›]?\s*\d+[.)]\s+')

    def continuation(line, column):
        # A wrapped option row can start with "·" (as in cursor_in_menu): at the label column it is option text.
        return (line.strip() and len(line) - len(line.lstrip()) >= column
                and not (RULE_LINE.match(line) or DIALOG_FRAME.match(line)
                         or line.lstrip().startswith(('>', '❯', '›', '»'))))

    cursor_column = column = label.match(lines[cursor]).end()
    for line in lines[cursor + 1:tail_start]:
        if NUMBERED_ITEM.match(line):
            column = label.match(line).end()
        elif not continuation(line, column):
            return tail

    start = cursor
    for index in range(cursor - 1, -1, -1):
        line = lines[index]
        if NUMBERED_ITEM.match(line):
            start = index
        elif not continuation(line, cursor_column):
            break
    return lines[start:]


def menu_lines(lines, limit=80):
    """Include the question above the numbered menu, within the last `limit` rows."""
    lines = lines[-limit:]
    cursor = next((i for i in range(len(lines) - 1, -1, -1) if CURSOR_ITEM.match(lines[i])), None)
    if cursor is not None:
        # Skip the rule between options ("Type something." / "Chat about this"): the top rule has the question below it.
        after = lambda i: next((line for line in lines[i + 1:] if line.strip()), '')
        top = next((i for i in range(cursor - 1, -1, -1) if lines[i].strip() and RULE_LINE.match(lines[i]) and not NUMBERED_ITEM.match(after(i))), None)
        if top is not None:
            return lines[top + 1:]

    window = menu_window(lines, limit)
    if len(window) <= 30:
        return window
    index = len(lines) - len(window) - 1
    while index >= 0 and not lines[index].strip():
        index -= 1
    while index >= 0 and lines[index].strip() and not RULE_LINE.match(lines[index]):
        index -= 1
    return lines[index + 1:]


MENU_HINT_START = detection_rules.pattern('common', 'MENU_HINT_START')


# Claude 2.1.358 draws this under the input box after a usage limit, while it will continue by itself. It is not a
# menu: the box below the limit banner takes a message and Enter as usual (B159).
CLAUDE_AUTO_CONTINUE = re.compile(r'⚠ Usage limit reached · limit resets [^·]+ Continuing automatically at [^·]+ '
                                  r'· esc to cancel')


def _past_auto_continue(rows):
    """The rows under the input box without that notice, matched whole. A narrow pane wraps it."""
    for end in range(2, min(len(rows), 8) + 1):
        if CLAUDE_AUTO_CONTINUE.fullmatch(' '.join(' '.join(rows[:end]).split())):
            return rows[end:]
    return rows


def claude_input_box(lines, row):
    """Distinguish a ruled draft from a menu whose key hint follows its closing rule.

    Claude 2.1.330 draws the session name in the top rule. A narrow pane drops the
    leading dashes and cuts the name with ….
    """
    return claude_input_box_bottom(lines, row) is not None


def claude_input_box_bottom(lines, row, *, draft_layout=False):
    """The index of the verified input box's closing rule, or None (see claude_input_box).
    draft_layout: each row between the input row and the closing rule must be empty or indented two spaces, as every
    captured draft continuation row is. The mode switch uses it before it presses a key."""
    if row is None or row < 0:
        return None
    above = next((line for line in reversed(lines[:row]) if line.strip()), '')
    if not above or not (RULE_LINE.match(above) or CLAUDE_NAMED_RULE.match(above)):
        return None
    for index in range(row + 1, len(lines)):
        line = lines[index]
        if INPUT_HINT.search(line) or MENU_HINT_START.match(line):
            return None
        if draft_layout and line and not line.startswith(('  ', '─')):
            return None
        if line.lstrip().startswith(tuple('─━│┃╭╮╰╯┌┐└┘├┤┬┴┼═║')):
            closing = line.rstrip()  # no indent: spaces must not make up for missing dashes
            if (not closing or closing.strip('─')
                    or _terminal_columns(line.rstrip()) != _terminal_columns(above.rstrip())):
                return None
            after = _past_auto_continue(lines[index + 1:])
            if any(INPUT_HINT.search(line) for line in after) or INPUT_HINT.search(joined_lines(after)):
                return None
            return index
    return None


# Claude Code 2.1.340 shell mode (server/fixtures/claude_2.1.340_shell_mode): a draft that starts with "!" turns the
# input marker "❯" into "!", and the "!" leaves the typed text. The row is "!", a no-break space, then the text after the
# "!" as typed ("! echo hi" shows "!\xa0 echo hi"). The hint "! for shell mode" replaces the mode row under the box.
CLAUDE_SHELL_ROW = re.compile(r'!(?:\xa0|$)')
CLAUDE_SHELL_HINT = '! for shell mode'
CLAUDE_SHELL_COLOUR = 211  # 38;5;211: the hint, in every state and version seen
# The "!" marker: 211 idle; while Claude or a "!" command runs, 246 (2.1.340) or 248 (2.1.358).
CLAUDE_MARKER_COLOURS = (211, 246, 248)
# Both box rules, one colour: 211 in 2.1.340; 2.1.337 keeps the normal box's grey 244 (fixtures claude_2.1.337_shell_mode).
CLAUDE_SHELL_RULE_COLOURS = (211, 244)


def _sgr_foreground(sequence, foreground):
    """The foreground colour after one SGR sequence: a 256-colour index, a basic colour code, or None (default)."""
    codes = [int(code or 0) for code in sequence[2:-1].split(';')]
    at = 0
    while at < len(codes):
        code = codes[at]
        if code in (38, 48, 58) and at + 1 < len(codes):
            count = 2 if codes[at + 1] == 5 else 4 if codes[at + 1] == 2 else 0
            if code == 38:
                foreground = codes[at + 2] if count == 2 and at + 2 < len(codes) else None
            at += count + 1
            continue
        if code in (0, 39):
            foreground = None
        elif 30 <= code <= 37 or 90 <= code <= 97:
            foreground = code
        at += 1
    return foreground


def _row_foreground(styled, row):
    """The foreground colour of the first visible character on a styled row. SGR state crosses rows."""
    foreground = None
    for index, text in enumerate(styled.split('\n')[:row + 1]):
        for part in re.split(r'(\x1b\[[0-9;]*m)', text):
            if ANSI_SGR.fullmatch(part):
                foreground = _sgr_foreground(part, foreground)
            elif index == row and part.strip():
                return foreground
    return None


def claude_shell_row(lines, row, styled=None):
    """True only for Claude's shell-mode input row, in one layout: the "!" row right under the top rule, continuation
    rows indented two spaces, the closing rule, then only status rows indented two spaces (no rule) and the shell-mode
    hint as the last row, with only known notices right of it or under it. With the styled capture, the hint must also
    be in the shell colour, both rules in one rule colour, and the "!" in a marker colour. A "! cmd" row in the chat
    has no rules around it; anything else is refused."""
    if row is None or not 1 <= row < len(lines) or not CLAUDE_SHELL_ROW.match(lines[row]) or not lines[row - 1].strip():
        return False  # the top rule sits right above the "!" row; claude_input_box_bottom checks that it is a rule
    bottom = claude_input_box_bottom(lines, row, draft_layout=True)
    if bottom is None:
        return False
    below = lines[bottom + 1:]
    while below and not CLAUDE_FOOTER_NOTICE.sub('', below[-1].rstrip()):
        below.pop()
    if not below or CLAUDE_FOOTER_NOTICE.sub('', below[-1].rstrip()) != '  ' + CLAUDE_SHELL_HINT:
        return False
    if any(line.strip() and (not line.startswith('  ') or line.lstrip().startswith(tuple('─━│┃╭╮╰╯┌┐└┘├┤┬┴┼═║')))
           for line in below[:-1]):
        return False  # Claude indents every footer row two spaces; another row or rule is a different screen
    if styled is not None:
        top = row - 1
        rule = _row_foreground(styled, top)
        return (_row_foreground(styled, row) in CLAUDE_MARKER_COLOURS
                and _row_foreground(styled, bottom + len(below)) == CLAUDE_SHELL_COLOUR
                and rule in CLAUDE_SHELL_RULE_COLOURS and _row_foreground(styled, bottom) == rule)
    return True


def claude_prompt_row(lines, styled=None):
    """The row of Claude's input marker: the last "❯" row, or a verified shell-mode row below it (claude_shell_row).
    The caller still verifies the box around a "❯" row."""
    row = next((i for i in reversed(range(len(lines))) if lines[i].startswith('❯')), None)
    shell = next((i for i in reversed(range(len(lines))) if CLAUDE_SHELL_ROW.match(lines[i])), None)
    if shell is not None and (row is None or shell > row) and claude_shell_row(lines, shell, styled):
        return shell
    return row


def menu_question(lines, agent=None):
    """Split a numbered terminal menu into its question and options so a phone can show it as a chat card, not a screen dump."""
    first = next((i for i, line in enumerate(lines) if NUMBERED_ITEM.match(line)), None)
    if first is None:
        return None
    clean = lambda line: re.sub(r'^\s*[│┃]\s*|\s*[│┃]\s*$', '', line).strip()
    above, index = [], first - 1
    while index >= 0 and not clean(lines[index]):  # the paragraph right above the options, not the chat before it
        index -= 1
    while index >= 0 and clean(lines[index]) and not RULE_LINE.match(lines[index]):
        above.insert(0, clean(lines[index]))
        index -= 1
    question = re.sub(r'^Question \d+/\d+:\s*', '', ' '.join(above))
    options, ruled, label, blank = [], False, 0, False
    for index, line in enumerate(lines[first:], first):
        match = re.match(r'^\s*([>❯›]?)\s*(\d+)[.)]\s+(.*\S)', line)
        if (options and blank and clean(line) and not match and not RULE_LINE.match(line)
                and clean(line) not in ('↓', '↑', '▼', '▲') and len(line) - len(line.lstrip()) < label
                and all(row.strip() and not NUMBERED_ITEM.match(row)
                        for row in '\n'.join(lines[index:]).rstrip().splitlines())):
            # After a blank row, the last paragraph left of the option labels, with no numbered row, is the footer,
            # even clipped ("Esc to canc…"). Text with more paragraphs or numbered rows below is not: a numbered line
            # of chat prose ("1. Send the task ...") runs on into the real menu or draft, as before.
            break
        blank = not line.strip()
        if match:
            label = match.start(3)
            text = match[3].strip()
            # Codex lays its lists out in columns: "GPT-6.2-Sol (current)  Latest workhorse model ...". The gap of two
            # or more spaces splits the name from its description. Only Codex: Claude's own-answer row holds the user's
            # text as typed, two spaces and all, and menu_choose erases exactly that text before it types a new answer.
            text, column = (re.split(r'\s{2,}', text, maxsplit=1) + [''])[:2] if agent == 'codex' else (text, '')
            # Claude's own-answer row: "Type something." until the user types, then their text. It sits right above
            # the rule line before "Chat about this". With the cursor on it, digit keys type text instead of choosing.
            if options and ruled and text == 'Chat about this':
                options[-1]['free'] = True
            options.append({'id': int(match[2]), 'text': text, 'detail': column.strip(), 'selected': bool(match[1])})
            if text == 'Type something.':
                options[-1]['free'] = True
            ruled = False
        elif options and (INPUT_HINT.search(line) or MENU_HINT_START.match(line)
                          and INPUT_HINT.search(joined_lines(lines[index:index + 3]))):
            break  # the key hint ends the menu; in a narrow pane it wraps, and a named input border follows
        elif options and clean(line) and RULE_LINE.match(line):
            ruled = True
        elif options and clean(line) in ('↓', '↑', '▼', '▲'):
            continue  # a scroll mark: the list goes on past the screen
        elif options and clean(line) and not INPUT_HINT.search(line):
            options[-1]['detail'] = (options[-1]['detail'] + ' ' + clean(line)).strip()
    return {'question': question, 'options': options} if len(options) >= 2 else None


class MenuChanged(RuntimeError):
    pass


class ScreenPromptChanged(RuntimeError):
    def __init__(self, entry):
        version = _agent_version(entry) if entry.get('agent') == 'claude' else None
        detail = (f' Claude Code {version} may have changed the screen.' if version else
                  ' A newer Claude Code version may have changed the screen. Tether knows screens through 2.1.337.')
        super().__init__('The terminal prompt changed or could not be verified. Review it before sending a key.' + detail)


class InputDraftNotReady(ScreenPromptChanged):
    def __init__(self, entry):
        RuntimeError.__init__(self, str(_unverified_restart_prompt(entry, action='send the draft')))


class AntigravityTrustRequired(ScreenPromptChanged):
    def __init__(self, entry=None):
        self.note = agy_trust_note(entry) if entry else ''
        RuntimeError.__init__(self, 'Antigravity is asking whether to trust this folder. '
                              'Answer with Yes or No in the chat; Esc and other keys close Antigravity here.'
                              + self.note)


class AntigravityScreenUnreadable(ScreenPromptChanged):
    def __init__(self, entry):
        version = _agent_version(entry)
        update = f'Antigravity {version}' if version else 'An Antigravity update'
        RuntimeError.__init__(self, 'Tether cannot read this Antigravity screen, so it did not send the key. '
                              f'Open the terminal to check. {update} may have changed its screen.')


class AntigravityQuestionKeyRefused(ScreenPromptChanged):
    def __init__(self, entry):
        self.note = agy_other_question_note(entry)
        RuntimeError.__init__(self, 'Antigravity shows a question with numbered rows that Tether does not know, so '
                              'it sent nothing. Answer it in the terminal.' + self.note)


class AntigravityToolPendingRefused(ScreenPromptChanged):
    def __init__(self, entry):
        self.note = agy_other_question_note(entry)
        RuntimeError.__init__(self, 'Antigravity reports that a tool waits for your confirmation, so Tether sent '
                              'nothing. Answer it in the terminal.' + self.note)


class AntigravityCommandKeyRefused(ScreenPromptChanged):
    def __init__(self, entry, checked=AGY_SHORT_VERSION):
        self.note = agy_short_note(entry, checked)
        RuntimeError.__init__(self, AGY_COMMAND_KEYS + self.note)


class AntigravityMcpKeyRefused(ScreenPromptChanged):
    def __init__(self, entry):
        self.note = agy_short_note(entry)
        RuntimeError.__init__(self, AGY_MCP_KEYS + self.note)


class AntigravityHostKeyRefused(ScreenPromptChanged):
    def __init__(self, entry):
        self.note = agy_short_note(entry, AGY_HOST_VERSION)
        RuntimeError.__init__(self, AGY_HOST_KEYS + self.note)


class AntigravityFileKeyRefused(ScreenPromptChanged):
    def __init__(self, entry):
        self.note = agy_short_note(entry)
        RuntimeError.__init__(self, AGY_FILE_KEYS + self.note)


class AntigravityListKeyRefused(ScreenPromptChanged):
    def __init__(self, entry):
        RuntimeError.__init__(self, AGY_LIST_KEYS + agy_screen_changed(entry))


class AgyQuestionMoved(RuntimeError):
    """agy's "Run this command?" or "Allow calling this tool?" screen changed between Tether's checks and the capture
    after them, and the change is only the cursor mark moving between the chooser's rows (agy_cursor_moved). Before a
    key this refuses; in the wait after a key it means "read again"."""


AGY_QUESTION_CHANGED = ('The Antigravity question changed while Tether answered it. Tether sent no key after the change. '
                        'Review it in the terminal.')


def agy_cursor_moved(base, screen, rows, footer=None):
    """B1360 r3 #2: True when the screen is the base screen, or the base screen with the cursor mark moved between the
    chooser rows that start on the given lines: every other cell is equal, each changed line swaps "> " and "  "
    at the left edge only, and exactly one of those rows has the mark (B1415: none or two is not a move). On a create
    or edit chooser (agy_amend_footer) the footer line must be the one agy draws for the row the mark is on, changed
    or not (r2 #4). In a narrow pane that footer can take one row more with No selected than with Yes: the rows below it
    move, or in a full pane the top rows leave the screen or come back (live, 1.6.4, B1544).
    Any other change returns False, even one that agy later reverts."""
    old, new = base.splitlines(), screen.splitlines()
    if len(old) != len(new):
        return False
    if footer is not None:
        return any(_agy_footer_moved(old, new, rows, footer, row) for row in rows)
    marked = [at for at in rows if at < len(new) and new[at].startswith('> ')]
    return len(marked) == 1 and all(a == b or at in rows and a[2:] == b[2:] and {a[:2], b[:2]} == {'> ', '  '}
                                    for at, (a, b) in enumerate(zip(old, new)))


def _agy_footer_moved(old, new, rows, footer, row):
    """True when `new` is exactly the screen agy draws from `old` with the cursor mark on line `row`: the mark on that
    one of the path's rows, the footer of that row, and every other line the same."""
    at, drawn = footer['at'], footer['rows'].get(row)
    if drawn is None:
        return False
    old, new = ([line.rstrip() for line in lines] for lines in (old, new))
    want = [*old[:at], *drawn, *old[at + footer['height']:]]
    for line in rows:
        want[line] = ('> ' if line == row else '  ') + want[line][2:]
    more = len(drawn) - footer['height']
    if more > 0:  # a full pane loses its top rows, another one blank rows at the bottom
        return new == want[more:] if old[-1] else not any(want[-more:]) and new == want[:-more]
    if more < 0:  # a full pane shows rows above again, which Tether cannot compare
        return new == want + [''] * -more or bool(old[-1]) and new[-more:] == want
    return new == want


# B1415 r1 #4, r2 #4: agy 1.5.30's create and edit choosers draw this footer with Yes selected and add "tab Amend · "
# with No selected (fixtures/antigravity_1.5.30_approval/README.md). The access chooser, the command choosers and
# folder trust keep one footer, so no footer change passes on them. Review r3 #6: the footers are the parser's
# AGY_DIFF_FOOTERS, so " · ctrl+r Review" (B1359) is in them; the rule keeps that hint as drawn and changes only Amend.
AGY_AMEND_FOOTERS = {text: {other_amend: other for other, other_amend in AGY_DIFF_FOOTERS
                            if other.replace(' · tab Amend', '').replace(' · tab amend', '')
                            == text.replace(' · tab Amend', '').replace(' · tab amend', '')}
                     for text, _ in AGY_DIFF_FOOTERS}  # each footer: the pair it belongs to, by "names tab Amend"
AGY_DIFF_QUESTIONS = ('Allow creation of this file?', 'Accept this file edit?')


def agy_amend_footer(card, screen):
    """The footer a cursor move may change on this verified agy approval: {'at': its first line, 'height': its rows,
    'rows': the footer rows agy draws for each chooser row's line (None: it cuts them)}, or None. Only a create or edit
    chooser whose footer is the one agy draws for the selected row has one."""
    if card.get('_agy_question') not in AGY_DIFF_QUESTIONS:
        return None
    rows_at = card['_agy_rows_at']
    lines = [line.rstrip() for line in screen.splitlines()]
    width = _agy_pane_width(lines, rows_at[0])
    at = rows_at[-1] + 2  # each row of these choosers takes one line, and one blank line follows (_agy_chooser)
    text = (_agy_unwrap_footer(lines, width, AGY_DIFF_FOOTERS, at) or lines)[at]
    pair = AGY_AMEND_FOOTERS.get(text)
    selected = rows_at[card['_selected']]
    if not pair or text != pair[selected == rows_at[-1]]:
        return None
    rows = {line: _agy_footer_rows(pair[row > 0], width) for row, line in enumerate(rows_at)}
    if rows[selected] is None:
        return None
    return {'at': at, 'height': len(rows[selected]), 'rows': rows}


class AntigravityPanelKeyRefused(ScreenPromptChanged):
    def __init__(self):
        RuntimeError.__init__(self, 'This Antigravity panel does not offer that key. Open the terminal to use it.')


class AcpScreenWriteRefused(ScreenPromptChanged):
    """An ACP tab refused a screen write or a stale ACP state transition (maps to HTTP 409)."""

    def __init__(self, message):
        RuntimeError.__init__(self, message)


def _refuse_acp_screen_write(entry):
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        import agy_acp
        raise AcpScreenWriteRefused(agy_acp.screen_write_refused(entry))


def require_antigravity_key_screen(entry, key, run=subprocess.run):
    _refuse_acp_screen_write(entry)
    screen = prompt_actions.plain(capture(entry, run, styled=True))
    # Only respond_approval answers agy's choosers, bound to the card and checked again before each key: a raw key
    # carries no approval id, and Enter answers whichever row the cursor is on. So folder trust, every approval card
    # and any other numbered row the composer does not prove to be transcript refuse here, before the panel and
    # composer checks (B1415 r1 #1, r2 #1).
    refuse_agy_question_screen(entry, screen)
    rows = [row.rstrip() for row in screen.splitlines()]
    if panel := antigravity_panel(rows):
        if key not in panel['keys']:
            raise AntigravityPanelKeyRefused()
        return
    if (box := _antigravity_composer(rows)) and not _is_antigravity_panel_header(' '.join(box[2].split())):
        # A clipped panel header can look like an indented composer footer.
        return
    # B1415: no approval card takes a raw key on agy. The known choosers refused above; a card left here is a chooser
    # Tether does not know, so it is read-only too. A chooser that wraps or scrolled off names the version.
    refuse_agy_question_words(entry, screen)
    raise AntigravityScreenUnreadable(entry)


AGY_TYPE_DRAFT = ('Antigravity’s input box already has text, so Tether typed nothing: Enter would send that text '
                  'too. Send or clear it in the tab first.')


def require_antigravity_type_screen(entry, run=subprocess.run, *, enter=False):
    _refuse_acp_screen_write(entry)
    styled = capture(entry, run, styled=True)
    screen = prompt_actions.plain(styled)
    # B1415 r1 #1: typed text answers a chooser as a key does ("1", then Enter), so a question refuses before the
    # composer check, as on the key route.
    refuse_agy_question_screen(entry, screen)
    if antigravity_input_box(screen.splitlines(), busy_ok=True):
        # B1415 r3 #2: with Enter, the draft must be empty before Tether types. Then the check before Enter can
        # prove that the draft is exactly the typed text, and Enter cannot send Mak's own draft.
        if enter and _agy_composer_text(styled, screen) != '':
            raise DraftError(AGY_TYPE_DRAFT)
        return
    refuse_agy_question_words(entry, screen)
    raise AntigravityScreenUnreadable(entry)


class AntigravityStopRefused(ScreenPromptChanged):
    def __init__(self, working, entry=None, screen=None, *, question=None):
        if question is not None:
            # B1415 r3 #4: a question Tether detects (agy_question_refusal) refuses before the working check.
            message = ('Antigravity shows a question, so Tether did not send Escape. Answer it in the terminal.'
                       + question.note)
        elif working is False:
            message = 'Antigravity already finished this turn, so Tether did not send Escape.'
        else:
            # B1415 r1 #6: on a chooser the note names the version Tether checked that question on.
            message = ('Tether cannot verify that Antigravity is working, so it did not send Escape. '
                       'Open the tab to check.' + agy_screen_note(entry, screen))
        RuntimeError.__init__(self, message)


def screen_stamp(entry):
    """Return the transcript revision, or None when an expected transcript is unreadable."""
    if transcript := entry.get('transcript'):
        try:
            stamp = os.stat(transcript)
        except FileNotFoundError:
            # A new session shows its startup dialogs (folder trust) before Claude writes the transcript.
            # The file appearing later changes the stamp, so a key for that dialog cannot land after it.
            return ('missing',)
        except OSError:
            return None
        return (stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns)
    return ()  # Startup dialogs can appear before a transcript exists.


def screen_revision(entry, kind, content):
    """Bind the content to the pane, conversation and transcript revision."""
    stamp = screen_stamp(entry)
    if stamp is None:
        return None
    return prompt_actions.digest([prompt_actions.identity(entry), stamp, kind, content])


def screen_binding(entry, kind, content, keys):
    keys = list(keys)
    revision = screen_revision(entry, kind, [content, sorted(keys)]) if keys else None
    return {'screenPrompt': revision, 'screenKeys': keys} if revision else {}


def _claude_approval(screen):
    return approval(screen, True)


def _bind_approval(entry, card):
    text_id = card['id'] if card else None
    instance = approval_identity.observe(entry, text_id, anchored=not (card or {}).get('_trust'))
    if card is None:
        return None
    identifier = screen_revision(entry, 'approval', [text_id, instance])
    keys = pane_approval_keys(entry, card)
    return dict(card, id=identifier, text_id=text_id, actionable='Enter' in keys and bool(identifier), _keys=keys)


def bound_approval(entry, screen):
    return _bind_approval(entry, _claude_approval(prompt_actions.plain(screen)))


def permissions_binding(entry, dialog):
    return screen_binding(entry, 'permissions', dialog, permissions_keys(dialog))


def picker_binding(entry, picker):
    return screen_binding(entry, 'picker', picker, picker_keys(picker))


def heads_up_binding(entry, card):
    return screen_binding(entry, 'heads-up', card, (option['key'] for option in card['options']))


USAGE_LIMIT_FOOTER = 'enter to confirm · esc to cancel'
USAGE_LIMIT_WAIT = 5  # seconds for Claude's input box after Escape closes the usage-limit menu


def usage_limit_menu(screen):
    """Claude's "What do you want to do?" menu after a usage limit, at the bottom of this plain screen (B159)."""
    lines = [line.rstrip() for line in screen.splitlines() if line.strip()]
    for wrapped in (1, 2, 3):  # a narrow pane wraps the footer
        if ' '.join(line.strip() for line in lines[-wrapped:]) == USAGE_LIMIT_FOOTER:
            lines = lines[:-wrapped]
            break
    else:
        return False
    for at in range(len(lines) - 1, 0, -1):
        if lines[at].strip() == 'What do you want to do?':
            break
    else:
        return False
    if not re.fullmatch(r'▔{10,}', lines[at - 1]):  # column 0, so chat that quotes the menu does not count
        return False
    options = []
    for line in lines[at + 1:]:
        if row := re.fullmatch(r'\s*(?:❯\s*)?\d\. (.+)', line):
            options.append(row[1])
        elif options and line.startswith('     '):  # a narrow pane wraps a long option onto indented rows
            options[-1] += ' ' + line.strip()
        else:
            return False
    return 'Stop and wait for limit to reset' in options and any(line.lstrip().startswith('❯') for line in lines[at + 1:])


def clear_usage_limit_menu(entry, run=subprocess.run, sleep=time.sleep):
    """Close Claude's usage-limit menu with one Escape, which picks nothing and spends nothing. False, and no key,
    on any other screen or one that cannot be read: delivery then reports its own error. The caller holds SEND_LOCK."""
    if entry.get('agent') != 'claude':
        return False

    def shown():
        styled = capture(entry, run, styled=True)
        return styled if usage_limit_menu(prompt_actions.plain(styled)) else None

    try:
        if not shown():
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    with ask_bridge.screen_reply(entry):
        styled = shown()
        if not styled:
            return False
        binding = screen_key_prompt(entry, styled, run)[1]
        if 'Escape' not in binding.get('screenKeys', ()):
            return False
        verify(entry, run)  # the listed pane may be seconds old: same agent, same conversation, not in copy mode
        verify_screen_key(entry, binding['screenPrompt'], 'Escape', run)
        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Escape'], check=True, capture_output=True, timeout=5)
        escape_sent(entry)
        for _ in range(int(USAGE_LIMIT_WAIT / .1)):
            sleep(.1)
            if not shown():
                return True
    raise RuntimeError("Tether pressed Escape on that helper's usage-limit menu, but it did not close. "
                       'Nothing was sent. Look at the tab.')


def screen_key_prompt(entry, styled, run=subprocess.run, *, heads_up=False, parse_screen=None, login_screen=None,
                      dialog=None):
    """Return the current Claude control and only the keys its display proves."""
    import claude_dialog
    import footer
    import side_question

    parse = parse_screen or _parse_screen
    screen = parse(prompt_actions.plain, styled)
    if side := parse(side_question.detect, screen, styled):
        keys = ('Escape', 'f') if side['done'] and side['fork'] else ('Escape',)
        return 'side', screen_binding(entry, 'side', side, keys)
    if request := parse(_claude_approval, screen):
        keys = pane_approval_keys(entry, request)
        instance = approval_identity.observe(entry, request['id'], anchored=not request['_trust'])
        return 'approval', screen_binding(entry, 'approval-key', [instance, request['_selected']], keys)
    if permissions := parse(permissions_dialog.parse, screen, styled):
        return 'permissions', permissions_binding(entry, permissions)
    if parse(_settings_row, parse(_attention_lines, screen)) is not None:
        dialog = dialog or claude_dialog.read(entry, styled, run, parse_screen=parse)
        return 'dialog', screen_binding(entry, 'dialog', dialog, sorted(claude_dialog.allowed(dialog))) if dialog else {}
    confirm = parse(choice_state.claude_confirm_menu, styled)
    if not confirm and parse(choice_state.ask_review_346, styled):
        confirm = verified_numbered_menu(entry, styled, parse_screen=parse)
        if not confirm:
            return 'menu', {}
    if confirm:
        selected = next(option['id'] for option in confirm['options'] if option['selected'])
        return 'menu', screen_binding(entry, 'menu-key', [menu_digest(confirm), selected],
                                      ('Up', 'Down', 'Enter', 'Escape'))
    if current := parse(choice_state.ask_current, styled, True):
        menu = verified_numbered_menu(entry, styled, parse_screen=parse)
        if not menu or not (revision := menu_digest(menu)):
            return 'menu', {}
        keys = ['Escape']
        if current['total'] > 1:
            keys.append('Left')
            if 'Tab/Arrow keys to navigate' in current['hints']:
                keys.append('Tab')
        return 'menu', screen_binding(entry, 'menu-key', revision, keys)
    picker = parse(claude_model_key_picker, screen) or parse(claude_picker, screen, styled)
    if picker:
        return 'picker', picker_binding(entry, picker)
    if dialog := dialog or claude_dialog.read(entry, styled, run, parse_screen=parse):
        return 'dialog', screen_binding(entry, 'dialog', dialog, sorted(claude_dialog.allowed(dialog)))
    hint = claude_hints.earlier_case(next((line.strip() for line in reversed(screen.splitlines()) if line.strip()), ''))
    login = screen if login_screen is None else login_screen
    link = parse(_screen_login_link, login, 'claude')
    if not link and login_screen is None and hint == 'Esc to cancel':
        login = login_capture(entry, screen, run, parse_screen=parse)
        link = parse(_screen_login_link, login, 'claude')
    if link:
        keys = ['Escape'] if hint == 'Esc to cancel' else []
        return 'prompt', screen_binding(entry, 'login-key', [link['url'], hint], keys)
    if heads_up and (card := footer.parse(styled, visible_keys=True)['heads_up']):
        return 'heads-up', heads_up_binding(entry, card)
    return None, {}


def verify_screen_key(entry, identifier, key, run=subprocess.run, *, heads_up=False):
    """The caller holds SEND_LOCK. Read a new screen before handing the key to tmux."""
    if not isinstance(identifier, str) or not identifier:
        raise ScreenPromptChanged(entry)
    stamp = screen_stamp(entry)
    frame = capture(entry, run, styled=True)
    kind, current = screen_key_prompt(entry, frame, run, heads_up=heads_up)
    if ((kind == 'heads-up') != heads_up or current.get('screenPrompt') != identifier
            or key not in current.get('screenKeys', ()) or screen_stamp(entry) != stamp):
        raise ScreenPromptChanged(entry)
    return kind


def choose_permissions_tab(entry, identifier, target, run=subprocess.run, sleep=time.sleep):
    """Check the permissions card before each arrow and wait for the resulting tab."""
    def look():
        stamp = screen_stamp(entry)
        styled = capture(entry, run, styled=True)
        screen = prompt_actions.plain(styled)
        dialog = permissions_dialog.parse(screen, styled)
        if not dialog or not permissions_keys(dialog) or screen_stamp(entry) != stamp:
            raise ScreenPromptChanged(entry)
        return dialog

    if not isinstance(identifier, str) or not identifier:
        raise ScreenPromptChanged(entry)
    stamp = screen_stamp(entry)
    current = look()
    if permissions_binding(entry, current).get('screenPrompt') != identifier or screen_stamp(entry) != stamp:
        raise ScreenPromptChanged(entry)
    tabs = current['tabs']
    if target not in tabs:
        raise ValueError('Choose one of the displayed permissions tabs.')
    epoch = screen_revision(entry, 'permissions-tabs', tabs)
    at, end = tabs.index(current['tab']), tabs.index(target)
    direction = 1 if (end - at) % len(tabs) <= (at - end) % len(tabs) else -1
    key = 'Right' if direction == 1 else 'Left'

    def same_dialog():
        dialog = look()
        if dialog['tabs'] != tabs or not epoch or screen_revision(entry, 'permissions-tabs', tabs) != epoch:
            raise ScreenPromptChanged(entry)
        return dialog

    def moved_tab():
        dialog = same_dialog()
        return dialog if dialog['tab'] != tabs[at] else None

    while at != end:
        with ask_bridge.screen_reply(entry):
            verify(entry, run)
            dialog = same_dialog()
            if dialog != current or key not in permissions_keys(dialog):
                raise ScreenPromptChanged(entry)
            run([paths.TMUX, 'send-keys', '-t', entry['id'], key], check=True, capture_output=True, timeout=5)
        current = _wait_for_picker_redraw(moved_tab, sleep)
        at = (at + direction) % len(tabs)
        if current is None or current['tab'] != tabs[at]:
            raise ScreenPromptChanged(entry)


def pane_approval_keys(entry, card):
    """The keys this pane may send to the card: approval_keys, and none for a trust card about another folder."""
    return approval_keys(card) if trust_folder_ok(entry, card) else []


def approval_keys(card):
    labels = [' '.join(option['text'].split()) for option in card['options']]
    if (not card['actionable'] or not 2 <= len(labels) <= 4 or len(set(labels)) != len(labels)
            or any('…' in label for label in labels)):
        return []
    if card['_trust']:
        if set(labels) not in ({'No, exit', 'Yes, I trust this folder'},
                               {'No, exit', 'Yes, I trust this folder and its repository'},
                               *({'No, exit', yes} for yes in CLAUDE_TRUST_CARDS.values())):
            return []
    elif card['_plan']:
        # The latest plan chooser ends with a feedback row; the older one also offered "No, keep planning".
        if labels[-1] == 'Tell Claude what to change':
            labels = labels[:-1]
        elif labels[-1] != 'No, keep planning':
            return []
        if labels[-1:] == ['No, keep planning']:
            labels = labels[:-1]
        if not labels or not all(label in CLAUDE_PLAN_ALLOW for label in labels):
            return []
    else:
        *allows, reject = labels
        if (reject not in CLAUDE_PERMISSION_REJECT or not APPROVAL_ONCE.fullmatch(allows[0])
                or not all(CLAUDE_PERMISSION_ALLOW.fullmatch(label) for label in allows[1:])):
            return []
    keys = ['Up', 'Down', 'Enter']
    hints = set(card['_footer'].split(' · '))
    if 'Esc to cancel' in hints and hints <= CLAUDE_APPROVAL_FOOTER:
        keys.append('Escape')
    return keys


def permissions_keys(dialog):
    tabs, tab = dialog['tabs'], dialog['tab']
    if (not dialog['verified'] or tab not in permissions_dialog.TAB_NAMES or tab not in tabs
            or set(tabs) - permissions_dialog.TAB_NAMES or len(set(tabs)) != len(tabs)):
        return []
    hints = set(claude_hints.earlier_case(dialog['hint']).split(' · '))
    keys = []
    if hints.intersection({'Esc to cancel', 'Esc to close', 'Esc to apply', 'Esc to close and apply'}):
        keys.append('Escape')
    if len(tabs) > 1 and '←/→ to switch' in hints:
        keys.extend(('Left', 'Right'))
    if '↑/↓ to navigate' in hints:
        keys.append('Up')
    if (hints.intersection({'↑/↓ to navigate', '↓ to navigate', '↓ to select'})
            or dialog['hint'] and dialog['selected'] is not None):
        keys.append('Down')  # A single marked row proves Down even when a narrow pane clips the hint.
    if hints.intersection({'Enter to select', 'Enter to confirm'}):
        keys.append('Enter')
    if (tab == 'Recently blocked' and dialog['selected'] is not None
            and hints.intersection({'r to retry', 'r to retry the command'})
            and not any(re.search(r"can['’]t be approved here", line, re.I) for line in dialog['lines'])):
        keys.append('r')
    return keys


def picker_keys(picker):
    # Claude 2.1.341 and later write the key names in lower case ("enter to save · esc to cancel", B1319). Only that
    # case may differ: each hint must still match whole.
    hints = {hint.casefold() for hint in re.split(r' [·•] ', picker['hint'])}
    keys = []
    if hints.intersection({'enter to continue', 'enter to confirm', 'enter to expand',
                           'enter to save', 'enter to set as default'}):
        keys.append('Enter')
    if 'esc to cancel' in hints:
        keys.append('Escape')
    if len(picker['items']) > 1 or picker['more_above'] or picker['more_below']:
        keys.extend(('Up', 'Down'))
    if picker.get('effort'):
        keys.extend(('Left', 'Right'))
    return keys


def claude_model_key_picker(screen):
    """Read a numbered Claude model picker from the current pane, without consulting scrollback."""
    import model_picker

    shown = model_picker.region(screen, 'Select model')
    if not shown or shown[0].strip() != 'Select model' or not model_picker.picker_open('claude', screen):
        return None
    picker = model_picker.parse_claude(screen)
    if not picker or sum(row['selected'] for row in picker['rows']) != 1:
        return None
    if (any('…' in row['label'] for row in picker['rows'])
            or len(picker['rows']) != sum(bool(model_picker.NUMBERED.match(line) or model_picker.more_row(line))
                                          for line in shown)):
        return None
    stop, _ = model_picker.claude_footer(shown)
    return {'title': shown[0].strip(), 'text': '\n'.join(shown).strip(),
            'items': [{'text': row['label'], 'selected': row['selected']} for row in picker['rows']],
            'hint': joined_lines(shown[stop:]).strip(), 'effort': picker['effort'] if any(
                line.strip().endswith('←/→ to adjust') for line in shown[:stop]) else None,
            'more_above': any(model_picker.MORE_ABOVE.fullmatch(line) for line in shown),
            'more_below': any(model_picker.MORE_BELOW.fullmatch(line) for line in shown)}


def _agent_version(entry):
    version = entry.get('agent_version')
    if entry['agent'] == 'claude' and not version and entry.get('owner_pid'):
        # Before its first turn Claude has no transcript. The native install runs .../claude/versions/VERSION.
        try:
            exe = os.readlink(os.path.join(procinfo.ROOT, str(entry['owner_pid']), 'exe'))
            if os.path.basename(os.path.dirname(exe)) == 'versions':
                version = os.path.basename(exe)
        except (OSError, TypeError, ValueError):
            pass
    if entry['agent'] == 'codex' and not version:
        # The running binary drew the screen. Codex keeps the first version's session_meta on resume (review 19).
        version = _codex_package_version(entry)
    if entry['agent'] == 'codex' and not version:
        try:
            with open(entry['transcript'], 'rb') as stream:
                first = json.loads(stream.readline(65536))
            if first.get('type') == 'session_meta':
                version = first['payload'].get('cli_version')
        except (KeyError, AttributeError, OSError, TypeError, ValueError):
            pass
    if entry['agent'] == 'antigravity' and not version:
        version = current_report(entry).get('version')
    if isinstance(version, str) and re.fullmatch(r'v?\d+\.\d+\.\d+(?:[-+][\w.-]+)?', version):
        return version
    return None


_package_versions = {}


def _codex_package_version(entry):
    """The version in the package.json of the running Codex binary (npm ships it as @openai/codex, with a platform
    suffix such as 0.172.0-linux-x64). None when the binary on disk was replaced since the process started."""
    key = (entry.get('owner_pid'), entry.get('process_start'))
    version = _package_versions.get(key, '')  # one lookup: another thread can clear the cache
    if version != '':
        return version
    version = None
    try:
        exe = os.readlink(os.path.join(procinfo.ROOT, str(entry['owner_pid']), 'exe'))
        if not exe.endswith(' (deleted)'):
            for folder in list(Path(exe).parents)[:6]:
                package = folder / 'package.json'
                if package.is_file():
                    data = json.loads(package.read_text())
                    if data.get('name') == '@openai/codex' and isinstance(data.get('version'), str):
                        version = re.sub(r'-(?:linux|darwin|win32)-[\w-]+$', '', data['version'])
                    break
    except (KeyError, OSError, TypeError, ValueError):
        version = None
    if len(_package_versions) > 64:
        _package_versions.clear()
    _package_versions[key] = version
    return version


def menu_refusal(entry, *, helper=False, check=False):
    agent = entry['agent']
    version = _agent_version(entry)
    name, captured = {'claude': ('Claude Code', '2.1.316, 2.1.318, 2.1.329, 2.1.330 and 2.1.334'),
                      'codex': ('Codex', '0.169.0 and 0.170.0')}.get(agent, (agent, ''))
    if version:
        detail = f' {name} {version} may have changed the screen.'
    elif captured:
        detail = f' A newer {name} version may have changed the screen. Tether knows version {captured}.'
    elif agent == 'antigravity':
        detail = ' The Antigravity version may use an unfamiliar screen.'
    else:
        detail = ''
    where = 'the helper' if helper else 'the terminal'
    action = 'check' if check else 'review'
    return f'The question changed or is no longer open. Open {where} to {action} it.{detail}'


def _open_claude_ask(entry):
    import agents
    try:
        return agents.open_claude_ask(entry)
    except OSError:
        return None


# Codex dialogs that Tether may dismiss, and the one (choice, label) it may pick in each. Never the choice that writes
# config, such as the nudge's "never show again".
DIALOGS = {'app-signin': (2, 'Back'), 'rate-nudge': (2, 'Keep current model')}


def verified_numbered_menu(entry, frame, *, parse_screen=None, dialog=None):
    """Keep numbered display parsing separate from the evidence required to write. dialog: a DIALOGS name; the frame
    must show that dialog."""
    parse_screen = parse_screen or _parse_screen
    if dialog is not None:
        if entry['agent'] == 'codex' and dialog in DIALOGS:
            menu = parse_screen(choice_state.numbered_prompt, frame, 'codex')
            return menu if menu and menu.get('dialog') == dialog else None
        return None
    if entry['agent'] == 'codex':
        if trust_screen(entry, frame):  # only the verified trust card, never a generic menu read of it (B1170 r2)
            return parse_screen(choice_state.codex_trust_menu, frame)
        return parse_screen(choice_state.codex_numbered_menu, frame)
    if entry['agent'] != 'claude':
        return None
    if confirm := parse_screen(choice_state.claude_confirm_menu, frame):
        return confirm
    if review := parse_screen(choice_state.ask_review_346, frame):
        ask = _open_claude_ask(entry)
        if ask is None or ([' '.join(item['header'].split()) for item in ask['questions']]
                           != [header for header, _ in review['blocks']]):
            return None
        return choice_state.review_menu(review, [item['question'] for item in ask['questions']],
                                        ['claude review', ask['id']])
    if not (current := parse_screen(choice_state.ask_current, frame)):
        return None
    ask = _open_claude_ask(entry)
    if ask is None or len(ask['questions']) != current['total']:
        return None
    expected = ask['questions'][current['index']]
    options = [{'id': item['id'], 'text': item['label'], 'detail': item['description'],
                'selected': item['selected'], 'kind': item['kind'],
                **({'checked': item['checked']} if 'checked' in item else {}),
                **({'free': True, 'placeholder': choice_state.ASK_346_FREE if current.get('layout') == '2.1.346'
                    else 'Type something.'} if item['kind'] == 'free' else {})}
               for item in current['options']]
    normalize = lambda text: ' '.join(text.split())
    headers = [normalize(item['header']) for item in ask['questions']]
    visible_headers = [tab['label'] for tab in current['tabs']]
    # At 22 columns a single chip can be clipped to …, while the question and all options are still visible.
    if (expected['multi'] != current['multi']
            or (headers != visible_headers and visible_headers != ['…'])
            or normalize(expected['question']) != current['question']):
        return None
    preview = current.get('preview')
    if preview:
        labels = [normalize(item['label']) for item in expected['options']]
        # A cut preview hides at most as many rows as its text can wrap into: one per character, plus one per line.
        for item, source in zip(current['options'], expected['options']):
            text = source.get('preview') or ''
            if item.get('hidden') and item['hidden'] > len(text) + text.count('\n') + 1:
                return None
        # The screen shows labels only (no descriptions), so two labels that read the same cannot be told apart.
        if (not any(item.get('preview') for item in expected['options']) or len(set(labels)) != len(labels)
                or labels
                != [normalize(item['text']) for item in options[:-1]]):
            return None
    elif ([(normalize(item['label']), normalize(item['description'])) for item in expected['options']]
          != [(item['text'], item['detail']) for item in options if item['kind'] == 'option']):
        return None
    for item, source in zip(options, expected['options']):
        item.update(text=source['label'], detail=source['description'])
        if preview:
            item['preview'] = source.get('preview', '')
    return {'question': expected['question'], 'options': options, 'multi': current['multi'],
            'menu_identity': [current['index'], current['total'], headers[current['index']], ask['id']],
            'control': current['control'], 'ask': ask}


def menu_digest(menu):
    """Bind the question and options, independent of the cursor, checks and free-answer draft."""
    question = menu.get('question')
    options = menu.get('options')
    # Only a verified window of a longer list (a Codex model list) may start below row 1, and ↑ must say so.
    window = menu.get('window')
    start = options[0]['id'] if options and window else 1
    if (not question or not options or [option['id'] for option in options] != list(range(start, start + len(options)))
            or window is not None and window.get('above') != (start > 1)):
        return None
    content = [(option['id'], option['text'], option.get('detail')) if not option.get('free')
               else (option['id'], None, None) for option in options]
    payload = [question, content, menu.get('menu_identity')]
    if window is not None:
        payload.append([window['above'], window['below']])
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


CODEX_CARD_HEADINGS = (model_picker.CODEX_MODEL_HEADER, model_picker.CODEX_ADVANCED_HEADER)
CODEX_CARD_KEYS = 'Codex shows its model picker. Use the buttons on the card, or press keys in the terminal view.'


def codex_model_card(menu):
    """A card of the Codex model picker (0.177.3): the model list, an effort list, or Advanced Reasoning."""
    question = (menu or {}).get('question') or ''
    return question in CODEX_CARD_HEADINGS or question.startswith(model_picker.CODEX_EFFORT_HEADER)


CODEX_POPUP_ROW = re.compile(r'\s*(?:›\s*)?\d+\.\s|› {5}\S')  # from row 10 the number is blank


def codex_picker_shown(screen):
    """The Codex model picker may be open, even when it does not verify. Keys on such a screen need a verified card.
    Only the active popup counts: the key hint with esc on the last line, the rows above it (with their wrapped
    details and the ↑ and ↓ marks), and the heading right above the rows. A model heading in the chat above another
    menu is not the popup (review r3 #3)."""
    lines = screen.rstrip().splitlines()
    if not lines or 'esc ' not in lines[-1].lower() + ' ':
        return False
    at, rows = len(lines) - 2, False
    while at >= 0:
        line, text = lines[at], lines[at].strip()
        if CODEX_POPUP_ROW.match(line):
            rows = True
        elif text and text not in ('↑', '↓') and len(line) - len(line.lstrip()) < 4:
            break  # not a row, a mark, a blank or a row's wrapped detail: the bottom line of the heading
        at -= 1
    heading = []
    while rows and at >= 0 and lines[at].strip() and len(heading) < 4:  # the heading can wrap in a narrow pane
        heading.insert(0, lines[at].strip())
        at -= 1
    heading = ' '.join(' '.join(heading).split())
    return rows and (codex_model_card({'question': heading}) or heading == ' '.join(
        (model_picker.CODEX_ADVANCED_HEADER, model_picker.CODEX_ADVANCED_WARNING)))


def codex_card_read(entry, run, total, *, dialog=None, frames=None, shot=None):
    """(menu, card) from one capture that also measures the pane width. card: the Codex model picker is on screen.
    Its card verifies only when no line is wider than the pane, and for the model list only when the scroll marks
    agree with the installed Codex's model count. total: a list that keeps that count, so a write reads it once.
    shot: (frame, width) of a capture the caller already made, so all of its checks read one screen (B1334)."""
    frame, width = shot or capture_with_width(entry, run)
    if frames is not None:
        frames.append(frame)  # the same capture, for callers that also check it for a trust card (B1170)
    menu = verified_numbered_menu(entry, frame, dialog=dialog)
    plain = prompt_actions.plain(frame)
    if dialog is not None or not (codex_model_card(menu) or codex_picker_shown(plain)):
        return menu, False
    if not codex_model_card(menu) or not model_picker.codex_measured(plain.splitlines(), width):
        return None, True
    if menu['question'] == model_picker.CODEX_MODEL_HEADER:
        if not total:
            try:
                total.append(model_picker.codex_model_total(entry))
            except model_picker.PickerError:
                return None, True
        window = menu.get('window') or {}
        marks = ('↑' if window.get('above') else '') + ('↓' if window.get('below') else '')
        if not choice_state.codex_window_complete([option['id'] for option in menu['options']], marks, total[0]):
            return None, True
    return menu, True


CODEX_SCREEN_CHANGED = ('Codex shows another screen than the one you acted on, so Tether did not send the key. '
                        'Check the chat or use the terminal view.')
CODEX_TYPED_NO_ENTER = ('Tether typed the text into Codex and did not press Enter. Check the screen, then press '
                        'Enter in the terminal.')
CODEX_NOT_WORKING = 'Tether cannot verify that Codex is working, so it did not send Escape. Open the terminal to check.'


def codex_screen_binding(entry, plain_screen):
    """Name the screen behind a Codex card. A key from that card lands only while the pane still shows it."""
    return screen_revision(entry, 'codex-screen', ''.join(plain_screen.split()))


def codex_screen_note(entry):
    version = _agent_version(entry)
    return f' Codex {version} may have changed this screen.' if version else ''


def codex_takes_keys(entry, frame):
    """A screen off the composer takes a raw key or typed text only when Tether reads it as one that waits for them:
    an approval or a whole menu (B1334). Popups, the command center, the trust card and the model picker do not, and
    neither does a screen that Tether cannot read."""
    plain = prompt_actions.plain(frame)
    if trust_screen(entry, frame) or codex_picker_shown(plain):
        return False
    if menu := verified_numbered_menu(entry, frame):
        return not codex_model_card(menu)
    return bool(approval(plain, agent='codex') or choice_state.codex_panel(frame))


def codex_screen_check(entry, screen_prompt, shot):
    """Before a raw key or typed text on Codex (B1334). shot: (frame, width) of a fresh capture. With screen_prompt
    (the user acted on a card) the pane must still show that card's screen, and it must take keys. Without it (the
    user saw the chat) the composer must verify, so a queued Enter cannot confirm a dialog that opened meanwhile."""
    styled, width = shot
    if trust_screen(entry, styled):
        raise TrustCardOpen(TRUST_IN_TERMINAL)
    if screen_prompt is None:
        if codex_composer_start(styled, width) is None:
            raise MenuChanged(CODEX_SCREEN_CHANGED + codex_screen_note(entry))
    elif screen_prompt != codex_screen_binding(entry, prompt_actions.plain(styled)):
        raise MenuChanged(CODEX_SCREEN_CHANGED)
    elif not codex_takes_keys(entry, styled):
        raise MenuChanged(CODEX_SCREEN_CHANGED + codex_screen_note(entry))


def stop_codex(entry, run=subprocess.run):
    """Stop: one Escape, only into a verified composer of a working turn (B1334). Codex hides its status row while it
    streams a reply, so a busy transcript proves the turn too. The caller holds SEND_LOCK and verified the pane."""
    styled, _, start, _ = codex_verified_capture(entry, run)
    if start is None:
        raise MenuChanged(CODEX_SCREEN_CHANGED + codex_screen_note(entry))
    if not (codex_screen_working(prompt_actions.plain(styled)) or transcript_busy(entry.get('transcript'))):
        raise MenuChanged(CODEX_NOT_WORKING)
    run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Escape'], check=True, capture_output=True, timeout=5)


def codex_key_check(entry, key, revision, run=subprocess.run, *, screen_prompt=None):
    """A key from the chat (/key) on a Codex tab. On the model picker the only key is Cancel (Escape), bound to the
    revision of the card the user saw, on a measured capture of the whole card. A revision on another screen names a
    card that is gone. Every other key but Ctrl+C, which never confirms a choice, needs codex_screen_check."""
    shot = capture_with_width(entry, run)
    menu, card = codex_card_read(entry, run, [], shot=shot)
    if card:
        if key != 'Escape':
            raise MenuChanged(CODEX_CARD_KEYS)
        if menu is None or not revision or menu_digest(menu) != revision:
            raise MenuChanged(menu_refusal(entry))
    elif revision is not None:
        raise MenuChanged(menu_refusal(entry))
    elif key != 'C-c':
        codex_screen_check(entry, screen_prompt, shot)


TRUST_IN_TERMINAL = 'Codex asks to trust a folder. Choose Trust in the terminal: Tether does not answer it. Nothing was sent.'


class TrustCardOpen(MenuChanged):
    """Codex shows a folder trust card, so no raw key, typed text or generic answer may reach the pane (B1170)."""


def trust_unread(entry, sent=True):
    version = _agent_version(entry)
    known = f'Codex {version} may have changed the card. ' if version else ''
    return ('Codex asks to trust a folder, and Tether cannot read this card. ' + known
            + 'Answer it in the terminal.' + (' Nothing was sent.' if sent else ''))


def trust_screen(entry, frame):
    """The pane may show a Codex folder trust card, of any version, readable or not (choice_state.codex_trust_like).
    Codex draws the card before any session, alone on the screen, so a verified composer means the words are chat."""
    return (entry['agent'] == 'codex' and choice_state.codex_trust_like(frame)
            and not codex_composer_ready(prompt_actions.plain(frame)))


def refuse_trust_screen(entry, run=subprocess.run):
    """Refuse a write while the pane may show a Codex folder trust card (B1170 review r2). Enter confirms Trust, which
    Codex highlights first, and on 0.144.1 "1" or "y" grants it at once. Trust stays in the terminal: only
    menu_choose may answer the card, on a card it verifies, and only with Back. A failed capture refuses too."""
    if entry['agent'] != 'codex':
        return
    try:
        frame = capture(entry, run, styled=True)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError('Tether could not read the Codex screen. Nothing was sent.') from None
    if trust_screen(entry, frame):
        menu = verified_numbered_menu(entry, frame)
        trusted = menu and menu.get('menu_identity') == choice_state.CODEX_TRUST_IDENTITY
        raise TrustCardOpen(TRUST_IN_TERMINAL if trusted else trust_unread(entry))


def ask_result(entry, ask):
    """agents.claude_ask_result; a transcript that cannot be read is None, no proof."""
    import agents
    try:
        return agents.claude_ask_result(entry, ask)
    except OSError:
        return None


def drop_buffer(buffer, run):
    """Delete a paste buffer that a send left behind. A failed cleanup never replaces the send result (B1038, B1225).
    paste-buffer -d already deletes a pasted buffer, so callers skip this after a good paste."""
    try:
        run([paths.TMUX, 'delete-buffer', '-b', buffer], check=False, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _answer_rows(answer, width):
    """The rows a one-line answer takes: Claude wraps at words, and a wide character is never split. A long word
    starts its own row here, which can count one row too many, never one too few."""
    rows, used = 1, 0
    for word in answer.split(' '):
        sizes = [2 if unicodedata.east_asian_width(char) in 'WF' else 1 for char in word]
        if used and used + 1 + sum(sizes) <= width:
            used += 1 + sum(sizes)
            continue
        if used:
            rows, used = rows + 1, 0
        for size in sizes:
            if used + size > width:
                rows, used = rows + 1, 0
            used += size
    return rows


def refuse_long_answer(entry, answer, run, *, box=False, old=''):
    """Claude 2.1.346+ scrolls a question taller than the pane, and Tether cannot read it then: the typed text would
    stay unsent in a card it can no longer answer. So refuse such an answer before any key."""
    size = run([paths.TMUX, 'display-message', '-p', '-t', entry['id'], '#{pane_width} #{pane_height}'], check=True,
               capture_output=True, text=True, timeout=5).stdout.split()
    width, height = int(size[0]), int(size[1])
    rows = capture(entry, run).rstrip().splitlines()
    rule = next((i for i in range(len(rows) - 1, -1, -1) if re.fullmatch(r'─{3,}', rows[i].rstrip())), 0)
    # Measured on 2.1.358: 37 text columns in a 47-column pane; a multi-select row loses 4 more to its box.
    columns = max(width - (14 if box else 10), 2)
    needed = _answer_rows(answer, columns)
    # The new answer replaces the one on screen, so the rows that one wraps over are free again.
    freed = _answer_rows(old, columns) - 1 if old else 0
    # The card already holds one row for the answer. The spare row is for the hints, which can take a second
    # row when the cursor moves to the own-answer row.
    if needed + 1 > height - (len(rows) - rule) + freed:
        raise ValueError('This answer is too long for the terminal to show, so Tether sent nothing. '
                         'Shorten it, or type it in the terminal.')


def menu_choose(entry, choice, label=None, answer=None, run=subprocess.run, sleep=time.sleep, *, digest=None,
                current_prompt=None, revision=None, dialog=None):
    """Answer a numbered menu by moving the cursor, not by a digit key. A digit types text when the cursor sits on
    Claude's own-answer row, and then every later tap types more ("344"). So: read the cursor row, press Up or Down
    until it is on the chosen row (checking the screen after each press), then Enter. answer: text for the own-answer row;
    its old text is removed first. With a digest, verify the full prompt and preserve drafts.

    After Enter it returns only on proof that the answer arrived: Claude's transcript record, the next question, or
    the input box, each read from the screen twice. Else DeliveryUncertain. True: Mak's reply to a Claude question is
    in the transcript, which may restart a saved review. None: any other delivered choice. False: typed, not sent.

    On a Claude multi-select question, answer only types into the own-answer row, which ticks it: no Enter, so the
    user's Done submits it with the other ticks. An empty answer removes the text and its tick.

    The Codex folder trust card (B1170): its second option goes as Esc, which Codex reads as that option on any row,
    so it can never confirm Trust. Trust refuses before any key: it stays in the terminal."""
    if dialog is not None and ((choice, label) != DIALOGS.get(dialog) or answer is not None or not revision):
        raise ValueError('Tether can dismiss that dialog only with its safe option.')
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        import agy_acp
        if answer is not None:
            raise MenuChanged(agy_acp.screen_write_refused(entry))
        if current_prompt is not None and not current_prompt():
            raise MenuChanged('The question changed or is no longer open.')
        try:
            return agy_acp.answer_menu_question(entry, choice, label=label, revision=revision, digest=digest, run=run)
        except agy_acp.HostStale as exc:
            raise MenuChanged(str(exc)) from exc
    if entry['agent'] == 'antigravity':
        refuse_agy_list_keys(entry, run)  # B1360 r3 #3: before any key

    def confirm_cursor(index, typed=None):
        if not look(typed, writing=True)[0][index]['selected']:
            raise MenuChanged(menu_refusal(entry, helper=digest is not None))

    codex = entry['agent'] == 'codex'
    total, model_card, shown = [], False, []
    boxed = False  # typing into the own-answer row of a multi-select question

    def press(*keys, index, typed=None, check=False):
        with ask_bridge.screen_reply(entry):
            # A Codex model card is checked whole, on a measured capture, before every key (review r2 #2).
            if entry['agent'] == 'claude' or check or dialog is not None or model_card:
                confirm_cursor(index, typed)
            run([paths.TMUX, 'send-keys', '-t', entry['id'], *keys], check=True, capture_output=True, timeout=5)

    def look(typed=None, *, writing=False):
        nonlocal model_card, boxed
        untitled = None
        if writing:
            try:
                verify(entry, run, trust_card=True)
            except (CodexTitleUnread, CodexUnresolved) as refusal:
                # Codex sets its title only when a session starts. The folder trust card comes before that, so a
                # pane with no session may answer it, and only it, with every other check of the pane still in force.
                # Another client's thread of another folder then does not make the pane unresolved (B1374).
                try:
                    verify(entry, run, untitled=True, trust_card=True)
                except (CodexTitleUnread, CodexUnresolved):
                    raise refusal from None  # the pane's own refusal, as for any other screen
                untitled = refusal
        if codex:
            frames = []
            menu, card = codex_card_read(entry, run, total, dialog=dialog, frames=frames)
            frame = frames[0]
            model_card = model_card or card
            if menu and menu['question'] == model_picker.CODEX_ADVANCED_HEADER:
                # The Advanced Reasoning card names no model: Enter could set Max on another model (B1345).
                raise MenuChanged(str(model_picker.codex_advanced_refusal(entry)))
        else:
            frame = capture(entry, run, styled=True)
            menu = verified_numbered_menu(entry, frame, dialog=dialog)
        trust = menu.get('trust') if menu and menu.get('menu_identity') == choice_state.CODEX_TRUST_IDENTITY else None
        if not trust and trust_screen(entry, frame):
            raise TrustCardOpen(trust_unread(entry))  # a card Tether cannot read: no key, not even Back
        if untitled and not trust:
            raise untitled
        if trust_card and trust != trust_card[0]:
            raise MenuChanged(menu_refusal(entry, helper=digest is not None))
        trust_card[:] = [trust] if trust else []
        boxed = bool(answer is not None and digest is None and menu and menu.get('multi') and any(
            option['id'] == choice and option.get('placeholder') == choice_state.ASK_346_FREE
            for option in menu['options']))
        if not menu or menu.get('multi') and not boxed or current_prompt is not None and not current_prompt():
            raise MenuChanged(menu_refusal(entry, helper=digest is not None))
        shown[:] = [menu]
        content = menu_digest(menu)
        if expected is not None and expected != content:
            raise MenuChanged(menu_refusal(entry, helper=digest is not None))
        for option in menu['options']:
            if option.get('free'):
                # A wrapped answer breaks long words and CJK text anywhere, so compare without spaces.
                current = ''.join((option['text'] + option['detail']).split())
                wanted = typed if option['id'] == choice and typed is not None else (
                    None if digest is None else option.get('placeholder', 'Type something.'))
                if wanted is not None and current != ''.join(wanted.split()):
                    raise DraftError('The free-answer field has different text. Open the terminal to check its draft.')
        control = menu.get('control') if boxed else None
        # Next or Submit is below the own-answer row and can hold the cursor.
        return menu['options'] + ([{'id': None, 'text': '', 'selected': control['selected']}] if control else []), content

    expected = digest or revision
    trust_card = []
    options, expected = look(writing=True)
    target = next((i for i, option in enumerate(options) if option['id'] == choice), None)
    if target is None:
        raise RuntimeError('That option is gone. Reload and review the question again.')
    if trust_card:
        if answer is not None:
            raise ValueError('This option takes no text.')
        if label is not None and options[target]['text'] != label:
            raise MenuChanged(menu_refusal(entry))
        if choice == 1:
            raise MenuChanged(TRUST_IN_TERMINAL)
        with ask_bridge.screen_reply(entry):
            look(writing=True)
            run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Escape'], check=True, capture_output=True, timeout=5)
        return
    free = options[target].get('free', False)
    if answer is None and free:
        raise ValueError('Type your answer in the message box, then send it.')
    if answer is not None and not free:
        raise ValueError('This option takes no text.')
    placeholder = options[target].get('placeholder', 'Type something.')
    if answer is not None and not answer.strip() and not boxed:
        raise ValueError('Type your answer in the message box, then send it.')
    if answer is not None and placeholder == choice_state.ASK_346_FREE:
        if answer.strip() == 'Chat about this':
            raise ValueError('Tether reads that text as a different row, so it sent nothing. Type it in the terminal.')
        if answer.strip():  # removing an answer only makes the card shorter
            old = options[target]['text'] + (' ' + options[target]['detail'] if options[target]['detail'] else '')
            refuse_long_answer(entry, ' '.join(answer.split()), run, box=boxed, old='' if old == placeholder else old)
    if label is not None and not free and options[target]['text'] != label:
        raise MenuChanged(menu_refusal(entry))
    for _ in range(len(options) * 2 + 2):
        target = next((i for i, option in enumerate(options) if option['id'] == choice), None)
        if target is None or label is not None and not free and options[target]['text'] != label:
            raise MenuChanged(menu_refusal(entry))
        at = next((i for i, option in enumerate(options) if option['selected']), None)
        if at is None:
            raise RuntimeError('Could not find the cursor in the question. Open the terminal to answer it.')
        if at == target:
            break
        press('Down' if at < target else 'Up', index=at)
        for _ in range(20):  # up to 2 s for the redraw: a second press before it lands past the row
            sleep(.1)
            options, _ = look()
            moved = next((i for i, option in enumerate(options) if option['selected']), None)
            if moved != at:
                break
        else:
            raise RuntimeError('The cursor did not move. Open the terminal to answer it.')
        if moved is not None and ((moved > target) if at < target else (moved < target)):
            raise RuntimeError('The cursor jumped past that option. Open the terminal to answer it.')
        options, _ = look(writing=True)
    else:
        raise RuntimeError('Could not move to that option. Open the terminal to answer it.')
    if answer is not None:
        old = options[target]['text'] + (' ' + options[target]['detail'] if options[target]['detail'] else '')
        if old != placeholder or boxed and options[target].get('checked'):
            press('End', *['BSpace'] * (len(old) + 2), index=target)
            for _ in range(30):  # up to 3 s: Claude redraws a long draft's backspaces over several frames
                sleep(.1)
                row = look()[0][target]
                if row['text'] == placeholder and not row['detail'] and not row.get('checked'):
                    break
            else:
                raise RuntimeError('Could not clear the old answer. Open the terminal to answer it.')
        typed = ' '.join(answer.split())
        if boxed and not typed:
            return False
        buffer = 'tmux-mobile-' + uuid.uuid4().hex
        buffer_pending = True
        try:
            run([paths.TMUX, 'load-buffer', '-b', buffer, '-'], input=typed.encode(), check=True, capture_output=True, timeout=5)
            with ask_bridge.screen_reply(entry):
                confirm_cursor(target)
                run([paths.TMUX, 'paste-buffer', '-p', '-d', '-b', buffer, '-t', entry['id']], check=True, capture_output=True, timeout=5)
                buffer_pending = False
        finally:
            if buffer_pending:
                drop_buffer(buffer, run)
        for _ in range(30):  # up to 3 s for the redraw
            sleep(.1)
            try:
                row = look(typed)[0][target]
                if not boxed or row.get('checked'):
                    break
            except (DraftError, MenuChanged):  # a half-drawn frame; press() checks again
                pass
        else:
            if boxed:
                raise MenuChanged(menu_refusal(entry, check=True))
        if boxed:
            return False  # typed and ticked, not submitted: Done does that
    identity = shown[0].get('menu_identity') or []
    ask = identity[-1] if not codex and len(identity) > 1 else None  # a question card, not a confirm dialog
    reply = bool(ask) and options[target].get('kind') != 'chat' and (identity[0] != 'claude review' or choice == 1)
    press('Enter', index=target, typed=typed if answer is not None else None, check=True)
    if dialog is not None:
        return  # a known dialog's safe option: no question to prove, and no saved review to restart

    def after_enter():
        """'next': another question or menu. 'closed': the input box. None: the same menu, or an unread frame."""
        try:
            if codex:
                # A model card must verify whole here too: a half-drawn list would read as another menu.
                menu, card = codex_card_read(entry, run, total)
            else:
                frame = capture(entry, run, styled=True)
                menu, card = verified_numbered_menu(entry, frame), False
            if menu:
                return 'next' if menu_digest(menu) != expected else None
            if codex:
                return None if card or codex_verified_capture(entry, run)[2] is None else 'closed'
            lines = ANSI_SGR.sub('', frame).splitlines()
            return 'closed' if claude_input_box(lines, claude_prompt_row(lines, frame)) else None
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return None

    before, closed = None, False
    for _ in range(30):  # up to 3 s for the record or the redraw
        sleep(.1)
        outcome = ask and ask_result(entry, ask)
        if outcome == 'refused' and reply:
            raise DeliveryUncertain('Claude recorded the question as cancelled or interrupted, so your answer may not '
                                    'have arrived. Check the tab before you answer again.')
        if outcome:
            return reply or None
        seen = after_enter()
        if seen and seen == before:
            if not reply or seen == 'next':
                return None
            closed = True  # delivered; keep reading for the record, which alone restarts a saved review
        before = seen
    if not closed:
        version = _agent_version(entry)
        raise DeliveryUncertain('Tether pressed Enter but could not see the question close, so delivery is '
                                'unconfirmed. Check the tab before you answer again.'
                                + (f' Version {version} may have changed the screen.' if version else ''))


PROMPT_MARKERS = {'claude': ('❯',), 'codex': ('›', '»'), 'antigravity': ('>',)}


def menu_open(agent, lines):
    """A numbered menu waits at the bottom of the screen: two numbered rows, the cursor in the menu, and for Claude
    not a ruled draft that only looks like one. read_picker() uses the same test. attention() also accepts a Claude question that choice_state.ask_current
    reads whole."""
    tail = menu_window(lines)
    marker = PROMPT_MARKERS.get(agent)
    cursor_row = next((i for i in reversed(range(len(lines))) if CURSOR_ITEM.match(lines[i])), -1)
    return (sum(1 for line in tail if NUMBERED_ITEM.match(line)) >= 2 and cursor_in_menu(tail, marker)
            and not (agent == 'claude' and claude_input_box(lines, cursor_row)))


SGR_COLOR = re.compile(r'\x1b\[(?:[0-9;]*;)?38;5;(\d+)m')


def claude_picker(screen, styled=None):
    """cursor_picker, with each detail line folded into the entry above it. Claude's Rewind draws "No code changes"
    under each point in the same dim color as the key hint, and its cursor never stops on that line. Without the
    styled frame, or with no dim key hint, nothing is folded: picker_choose then refuses a detail row by itself."""
    picker = cursor_picker(screen)
    if not picker or not styled:
        return picker
    rows = styled.rstrip().splitlines()
    hint = next((SGR_COLOR.findall(row) for row in reversed(rows) if 'Esc to' in prompt_actions.plain(row)), None)
    if not hint:
        return picker
    dim = hint[-1]
    def faint(text):
        row = next((row for row in rows if prompt_actions.plain(row).strip() == text), None)
        colors = row is not None and SGR_COLOR.findall(row)
        return bool(colors) and set(colors) == {dim} and not PICKER_CURSOR.match(prompt_actions.plain(row))
    items = []
    for item in picker['items']:
        if items and not item['selected'] and faint(item['text']):
            items[-1]['detail'] = (items[-1].get('detail', '') + ' ' + item['text']).strip()
        else:
            items.append(dict(item))
    return {**picker, 'items': items}


def read_picker(entry, run=subprocess.run, *, styled=None):
    """The cursor list on screen now, in the order attention() checks: a numbered menu, then an unnumbered picker
    (Claude's Rewind, Codex lists). None when neither is open."""
    if styled is None:
        styled = capture(entry, run, styled=True)
    screen = prompt_actions.plain(styled)
    if entry['agent'] == 'claude' and (model := claude_model_key_picker(screen)):
        return model
    if menu_open(entry['agent'], screen.rstrip().splitlines()):
        menu = menu_question(menu_lines(screen.rstrip().splitlines()), entry['agent'])
        if menu and sum(1 for option in menu['options'] if option['selected']) == 1:
            choice = choice_state.parse(styled, entry['agent'])
            return {'items': menu['options'], 'question': menu['question'], 'numbered': True,
                    'multi': bool(choice and choice['selection'] == 'multi')}
        return None
    if entry['agent'] == 'codex':
        return choice_state.cursor_picker(styled, 'codex')
    if entry['agent'] == 'claude':
        return claude_picker(screen, styled)
    return None


def picker_row_key(item):
    """One row as the user saw it: its text, and its detail line when it has one. Two entries with the same text
    (Rewind points) differ by their detail. The UI builds the same key (pickRowKey in ChoiceExtras.tsx)."""
    detail = item.get('detail')
    return item['text'] + ('\n' + detail if isinstance(detail, str) and detail else '')


def picker_heading(picker):
    """The name of the list on screen: the question of a numbered menu; else the picker title, else its first line.
    The UI builds the same name (pickHeading in ChoiceExtras.tsx)."""
    if picker.get('numbered'):
        return picker.get('question') or ''
    return picker.get('title') or (picker.get('text') or '').split('\n')[0].strip()


def _wait_for_picker_redraw(look, sleep):
    for _ in range(20):  # up to 2 s for a screen to show the result of a key
        sleep(.1)
        result = look()
        if result is not None:
            return result
    return None


NO_TICKS = 'Tick at least one option, then choose Done.'
REVIEW_OPEN = 'Claude shows your answers to all questions. Open the terminal, check each answer, then choose Submit answers.'


def _wait_for_box(entry, run, sleep, revision, row, checked):
    """Return once the box of `row` shows `checked` on the same question, so the next read of the screen (the
    Dock's refresh) shows the tick the user made. Space was already sent: a box that does not change asks for a check."""
    def changed():
        menu = verified_numbered_menu(entry, capture(entry, run, styled=True))
        if not menu or menu_digest(menu) != revision:
            raise MenuChanged(menu_refusal(entry, check=True))
        if bool(menu['options'][row].get('checked')) == checked:
            return True
    if _wait_for_picker_redraw(changed, sleep) is None:
        raise MenuChanged(menu_refusal(entry, check=True))


def _finish_claude_multi(entry, menu, press, run, sleep):
    index, _, _, ask_id = menu['menu_identity']
    advance = index + 1 < menu['menu_identity'][1]  # the last question's "Next" opens the review
    ticks = [item['text'] for item in menu['options'] if item.get('checked')]
    press('Enter')

    def look():
        verify(entry, run)
        frame = capture(entry, run, styled=True)
        if advance:
            following = verified_numbered_menu(entry, frame)
            if following and following['menu_identity'][0] == index + 1 and following['menu_identity'][3] == ask_id:
                return True
        elif _open_claude_ask(entry) == menu['ask']:
            # 2.1.346+: the card shows every answer on this screen, and the user submits it there.
            return True if choice_state.ask_review_346(frame) else choice_state.ask_review(frame)
        elif menu['menu_identity'][1] == 1 and not choice_state.ask_current(frame):
            return True  # 2.1.358 sends one question's answer straight from Submit, with no review
        return None

    result = _wait_for_picker_redraw(look, sleep)
    if result is True:
        return
    if result:
        blocks = result['blocks']
        questions = [' '.join(item['question'].split()) for item in menu['ask']['questions']]
        if (result['selected'] and [question for question, _ in blocks] == questions
                and all(answer for _, answer in blocks) and _review_ticks_match(blocks[index][1], ticks)):
            if len(blocks) > 1:
                # Submit answers sends every answer, and the user saw only this question's ticks: earlier answers
                # can change in the terminal after they were chosen. The review stays open for the user.
                raise MenuChanged(REVIEW_OPEN)
            press('Enter', check=lambda: look() == result)
            return
    # The screen after Enter did not verify: send nothing more. The user checks it in the terminal.
    raise MenuChanged(menu_refusal(entry, check=True))


def _review_ticks_match(answer, ticks):
    # Claude 2.1.330 joins selected labels with commas and quotes labels that contain a delimiter or a quote.
    # Compare the labels in any order because their order can follow the order of selection.
    parts = re.findall(r'("(?:\\.|[^"\\])*"|(?:(?!, )[^"\n])+)(?:, |$)', answer)
    labels = [json.dumps(label, ensure_ascii=False) if ', ' in label or '"' in label else label for label in ticks]
    # A wrapped own answer reads back with a space where Claude broke a long word, so compare without spaces.
    bare = lambda texts: sorted(''.join(text.split()) for text in texts)
    return ', '.join(parts) == answer and bare(parts) == bare(labels)


def picker_choose(entry, row, labels, then='Enter', run=subprocess.run, sleep=time.sleep, heading=None, *, revision=None,
                  ticked=None, screen_prompt=None):
    """Move the cursor of a picker to one row, then press `then`: Enter chooses the row, Space ticks it in a
    multi-select list, and Up on the first row or Down on the last row shows the rows past the screen.

    Done (`then` Enter, no row) submits the ticked boxes of a numbered multi-select question. Its `labels` are the
    ticked rows the user saw; the boxes on screen must be the same.

    Space on a numbered multi-select question (a revision given) toggles a box, so `ticked` is the state of that box
    the user saw. The box on screen must be in that state.

    `labels` is the whole list the user saw (picker_row_key of each row) and `heading` the name of that list. The list
    on screen must match both before the first key and after each move, so the row index names one entry, never a
    look-alike, and never a row of another list. Numbered multi-select writes also bind the outstanding ask by
    revision at each check. Each move must show on screen before the next key:
    a slow redraw must not queue a second press that lands past the row."""
    if then not in ('Enter', 'Up', 'Down', 'Space'):
        raise ValueError('Invalid key.')
    _refuse_acp_screen_write(entry)
    if entry['agent'] == 'antigravity':
        refuse_agy_list_keys(entry, run)  # B1360 r3 #3: before any key
    submit = then == 'Enter' and row is None
    if then == 'Enter' and submit != (revision is not None):
        raise MenuChanged(menu_refusal(entry))
    if submit and (not isinstance(labels, list) or not all(isinstance(label, str) for label in labels)):
        raise MenuChanged(menu_refusal(entry))
    if not submit and (not isinstance(labels, list) or not labels or not all(isinstance(label, str) for label in labels)
                       or not isinstance(row, int) or isinstance(row, bool) or not 0 <= row < len(labels)
                       or not isinstance(heading, str)):
        raise ValueError('Choose a row first.')
    answering = then in ('Space', 'Enter')
    claude = entry['agent'] == 'claude'
    codex = entry['agent'] == 'codex'
    # Codex: Show more (Up or Down) on a scrolled model card is bound to that card's revision (review r2 #4).
    bound = (answering or claude or codex) and revision is not None
    total = []
    uses_screen_prompt = claude and not bound and screen_prompt is not None
    if bound and then == 'Space' and not isinstance(ticked, bool):
        raise MenuChanged(menu_refusal(entry))
    if not bound:
        verify(entry, run)

    def press(key, *, check=None):
        with ask_bridge.screen_reply(entry):
            if claude or codex and bound:
                if not bound:
                    verify(entry, run)
                if not (check() if check else look()[0] == at):
                    raise MenuChanged(menu_refusal(entry))
                if uses_screen_prompt and key not in offered:
                    raise ScreenPromptChanged(entry)
            run([paths.TMUX, 'send-keys', '-t', entry['id'], key], check=True, capture_output=True, timeout=5)

    picker_epoch = None
    offered = ()

    def look(*, first=False):
        nonlocal picker_epoch, offered
        menu = None
        target = row
        if bound:
            verify(entry, run)
        if bound and codex:
            menu, card = codex_card_read(entry, run, total)
            if (not card or not menu or then not in ('Up', 'Down') or menu['question'] != heading
                    or [picker_row_key(item) for item in menu['options']] != labels or menu_digest(menu) != revision):
                raise MenuChanged(menu_refusal(entry))
            at = [index for index, item in enumerate(menu['options']) if item['selected']]
            if len(at) != 1:
                raise MenuChanged(menu_refusal(entry))
            return at[0], target, len(menu['options']), menu
        stamp = screen_stamp(entry) if uses_screen_prompt else None
        frame = capture(entry, run, styled=True)
        if codex and not bound and (codex_model_card(verified_numbered_menu(entry, frame))
                                    or codex_picker_shown(prompt_actions.plain(frame))):
            # The model list moves only on a bound write: the UI sends the revision of the card it showed.
            raise MenuChanged(menu_refusal(entry))
        if bound:
            menu = verified_numbered_menu(entry, frame)
            if not menu or not menu.get('multi') or menu_digest(menu) != revision:
                raise MenuChanged(menu_refusal(entry))
            items = menu['options']
            control = menu.get('control')
            if submit:
                if not control:
                    raise MenuChanged(menu_refusal(entry))
                boxes = [picker_row_key(item) for item in items if item.get('checked')]
                if not boxes:
                    # Claude would go on, or show a review with "Some questions are unanswered".
                    raise MenuChanged(NO_TICKS)
                if sorted(boxes) != sorted(labels):
                    # The ticks changed in the terminal after the user looked: the revision names the question only.
                    raise MenuChanged(menu_refusal(entry))
            elif (menu['question'] != heading or [picker_row_key(item) for item in items] != labels
                  or items[row]['kind'] != 'option'
                  # The ticks changed in the terminal after the user looked: Space would invert the wrong state.
                  or then == 'Space' and bool(items[row].get('checked')) != ticked):
                raise MenuChanged(menu_refusal(entry))
            if control:
                # The unnumbered control sits above "Chat about this", or last where Claude draws no such row.
                below = len(items) - (items[-1]['kind'] == 'chat')
                items = [*items[:below], control, *items[below:]]
                if submit:
                    target = below
        else:
            if answering and claude and (choice_state.ask_current(frame) or {}).get('multi'):
                raise MenuChanged(menu_refusal(entry))
            picker = read_picker(entry, run, styled=frame)
            if uses_screen_prompt:
                kind, binding = screen_key_prompt(entry, frame, run)
                if kind != 'picker' or not binding or first and binding['screenPrompt'] != screen_prompt:
                    raise ScreenPromptChanged(entry)
                offered = binding['screenKeys']
                if first and then not in offered:
                    raise ScreenPromptChanged(entry)
                epoch = screen_revision(entry, 'picker-epoch', [heading, labels])
                if not epoch or screen_stamp(entry) != stamp or not first and epoch != picker_epoch:
                    raise ScreenPromptChanged(entry)
                picker_epoch = epoch
            if picker is None:
                raise RuntimeError('The list is no longer open.')
            if picker.get('numbered') and answering:
                if picker.get('multi'):
                    raise MenuChanged(menu_refusal(entry))
                raise ValueError('Choose a numbered option with its own button.')
            items = picker['items']
            if [picker_row_key(item) for item in items] != labels or picker_heading(picker) != heading:
                if uses_screen_prompt:
                    raise ScreenPromptChanged(entry)
                raise RuntimeError('The list changed. Review it again.')
        at = [index for index, item in enumerate(items) if item['selected']]
        if len(at) != 1:
            if submit:
                raise MenuChanged(menu_refusal(entry))
            raise RuntimeError(f'Could not find the cursor in the list. Open the terminal to choose ({entry["agent"]} may have a new screen layout).')
        return at[0], target, len(items), menu

    def moved_cursor():
        result = look()
        if result[0] != at:
            return result

    at, target, count, menu = look(first=True)
    for _ in range(count + 1):
        if at == target:
            if submit:
                _finish_claude_multi(entry, menu, press, run, sleep)
            elif bound and then == 'Space':
                press(then)
                _wait_for_box(entry, run, sleep, revision, row, not ticked)
            else:
                press(then)
            return
        key = 'Down' if at < target else 'Up'
        press(key)

        moved = _wait_for_picker_redraw(moved_cursor, sleep)
        if moved is None:
            if submit:
                raise MenuChanged(menu_refusal(entry))
            raise RuntimeError(f'The cursor did not move. Open the terminal to choose ({entry["agent"]} may have a new screen layout).')
        at, target, _, menu = moved
        if (at > target) if key == 'Down' else (at < target):
            if submit:
                raise MenuChanged(menu_refusal(entry))
            # The cursor jumped over the row: it is a line of the entry above, not a place the cursor stops.
            raise RuntimeError('That line is part of the entry above it. Choose the entry itself.')
    if submit:
        raise MenuChanged(menu_refusal(entry))
    raise RuntimeError(f'Could not move to that row. Open the terminal to choose it ({entry["agent"]} may have a new screen layout).')


def login_link(lines, agent=None):
    """A sign-in screen (Claude's /login, codex login): the sign-in URL, joined back from its wrapped lines, and whether
    the screen asks for a code. A wrapped URL is one link only on its first line, so a click opens a broken address."""
    # An earlier login in scrollback must never own the current input box.
    start = max((i + 1 for i, line in enumerate(lines) if re.match(r'^[❯›>]\s', line)), default=0)
    # Use the latest login link, including when history holds an earlier attempt.
    for index in range(len(lines) - 1, start - 1, -1):
        if 'https://' not in lines[index]:
            continue
        screen = '\n'.join(lines[index:])
        for name in (('claude', 'codex') if agent is None else (agent,)):
            if name not in login_flow.HOSTS:
                continue
            parsed = login_flow.parse_screen(name, screen)
            url = parsed['url']
            if url and (urlsplit(url).hostname == 'auth.openai.com' or '/oauth/' in url):
                code = name == 'claude' and bool(re.search(r'paste\s+code|authentication code|enter (?:the )?code', ' '.join(screen.split()), re.I))
                found = {'url': url, 'code': code}
                if parsed['user_code']:
                    found['user_code'] = parsed['user_code']
                if login_flow.CODE_ERROR.search(screen):
                    found['message'] = 'Sign-in code failed. Check the code and try again.'
                return found
    return None


def _login_needs_history(agent, screen):
    return agent in login_flow.HOSTS and re.search(
        r'Pastecodehereifprompted>|one-timecode', re.sub(r'\s+', '', screen), re.I) is not None


def login_capture(entry, screen, run=subprocess.run, *, parse_screen=None):
    """A resized pane can push the start of its URL into history. Only a live login field permits recovery."""
    if not (parse_screen or _parse_screen)(_login_needs_history, entry['agent'], screen):
        return screen
    return run([paths.TMUX, 'capture-pane', '-p', '-J', '-S', '-200', '-t', entry['id']],
               check=True, capture_output=True, text=True, timeout=5).stdout


_login_progress = {}
_login_progress_lock = threading.Lock()


def _screen_login_link(screen, agent):
    return login_link(screen.splitlines(), agent)


def login_progress(entry, screen, now=None, *, parse_screen=None):
    """Short-lived native login feedback. Store no URL, code, transcript, or credential."""
    key = (entry['id'], entry.get('owner_pid'), entry.get('process_start'), entry.get('thread'))
    link = (parse_screen or _parse_screen)(_screen_login_link, screen, entry['agent'])
    if not link and key not in _login_progress:
        return None
    now = time.monotonic() if now is None else now
    fingerprint = hashlib.sha256(link['url'].encode()).hexdigest() if link else None
    # Only inspect the live end of the screen, not old chat messages above a login.
    tail = '\n'.join(screen.rstrip().splitlines()[-15:])
    phase = 'done' if re.search(r'(?im)^\s*(?:[✓✔]\s*)?(?:Login successful|Successfully logged in|Logged in successfully|Authentication successful|Signed in successfully)\b', tail) else 'failed' if login_flow.CODE_ERROR.search(tail) else None
    with _login_progress_lock:
        for old_key, value in list(_login_progress.items()):
            if value['expires'] <= now:
                _login_progress.pop(old_key, None)
        state = _login_progress.get(key)
        if link and (not state or state['fingerprint'] != fingerprint):
            if len(_login_progress) >= 64:
                _login_progress.pop(next(iter(_login_progress)))
            state = {'fingerprint': fingerprint, 'phase': 'waiting', 'message': '', 'expires': now + login_flow.LIMIT}
            _login_progress[key] = state
        if not state:
            return None
        if phase:
            if state['phase'] != phase:
                state['expires'] = now + 30
            state.update(phase=phase, message='Signed in.' if phase == 'done' else 'Sign-in failed. Try again.')
        elif not link and state['phase'] == 'waiting':
            state.update(phase='unknown', message='Sign-in screen closed. Check the account in Plan usage.')
        return {key: state[key] for key in ('phase', 'message')} if state['phase'] != 'waiting' else None


def hint_rows(lines, agent):
    """The last 8 rows, where a key hint ("press Enter", "Esc to cancel") means the screen waits on the user.
    Claude Code hides its input box while a prompt or dialog waits. With the box on screen nothing waits on the user:
    rows above it are chat (the reply, a ✦ Heads up card, a notice) and rows under it are the footer (status line,
    mode, and notices such as "Continuing automatically at 9:30pm · Esc to cancel"). So no row counts then."""
    import footer  # footer imports this module
    if agent == 'claude' and footer.input_anchor(lines) is not None:
        return []
    return lines[-8:]


def _attention_lines(screen):
    return screen.rstrip().splitlines()


def _settings_row(lines):
    return next((index for index, line in enumerate(lines) if SETTINGS_TABS.match(line)), None)


def _has_input_hint(lines, agent):
    if not INPUT_HINT.search(joined_lines(hint_rows(lines, agent))):
        return False
    # A verified busy Antigravity composer uses "esc to cancel" for its running turn.
    return agent != 'antigravity' or antigravity_stop_state('\n'.join(lines)) is not True


def attention(entry, screen, working, now=None, login_screen=None, styled_screen=None, dialog=None, *, center=None,
              center_unread=None, parse_screen=None, read_only=False, screen_only=False):
    """Catch-all for any screen that waits on the user but is not a recognized approval.

    Returns the visible screen once the same situation has lasted ATTENTION_DELAY seconds, so redraws and
    transient states never flash a panel.
    """
    parse_screen = parse_screen or _parse_screen
    now = time.monotonic() if now is None else now
    lines = parse_screen(_attention_lines, screen)
    tail = lines[-30:]
    marker = PROMPT_MARKERS.get(entry['agent'])
    reason = None
    picker = None
    current = None
    menu = revision = None
    menu_fingerprint = None
    link = None
    tabs = parse_screen(_settings_row, lines) if entry['agent'] == 'claude' else None
    permissions = parse_screen(permissions_dialog.parse, screen, styled_screen) if entry['agent'] == 'claude' else None
    agy_panel = parse_screen(antigravity_panel_view, [row.rstrip() for row in screen.splitlines()]) if entry['agent'] == 'antigravity' else None
    if center is not None or center_unread:
        # A layout the reader refused still belongs to navigation. Show its screen without controls.
        reason, tail = 'command-center', lines
    elif (link := (parse_screen(_screen_login_link, login_screen, entry['agent']) if login_screen is not None
                   else parse_screen(login_link, lines, entry['agent']))):
        reason = 'prompt'
    elif permissions is not None:
        tab_row = max(index for index, line in enumerate(lines) if permissions_dialog.TAB_ROW.match(line))
        reason, tail = 'permissions', lines[tab_row:]
    elif agy_panel is not None:
        reason, tail = 'panel', agy_panel['lines']
    elif tabs is not None and dialog is not None:
        reason, tail = 'dialog', dialog['text'].splitlines()
    elif tabs is not None:
        # Claude's Settings dialog (/usage, /status ...) that claude_dialog could not read: show its text from the tab row.
        reason, tail = 'panel', lines[tabs:]
    elif entry['agent'] == 'claude' and (picker := parse_screen(claude_model_key_picker, screen)):
        reason, tail = 'picker', picker['text'].splitlines()
    elif (parse_screen(menu_open, entry['agent'], lines)
          # Claude's own question, read whole by the strict parser. menu_open misses it with the cursor on the
          # Submit or Next row, and in a narrow pane whose key hint wraps to a row that starts with "· ".
          or entry['agent'] == 'claude' and (
              (current := parse_screen(choice_state.ask_current, styled_screen or screen))
              or parse_screen(choice_state.claude_confirm_menu, styled_screen or screen)
              or parse_screen(choice_state.ask_review_346, styled_screen or screen))):
        reason = 'menu'
        tail = menu_window(lines)
        frame = styled_screen or screen
        menu = None if screen_only else verified_numbered_menu(entry, frame, parse_screen=parse_screen)
        revision = menu_digest(menu) if menu else None
        # A Claude question's alert identity stays the same if its transcript becomes readable.
        menu_fingerprint = revision if entry['agent'] == 'codex' and revision else (
            menu_digest(parse_screen(choice_state.numbered_prompt, frame, entry['agent']) or {}))
    elif ((entry['agent'] == 'claude' and (picker := parse_screen(claude_picker, screen, styled_screen)))
          or (entry['agent'] == 'codex' and (picker := parse_screen(choice_state.cursor_picker, styled_screen or screen, 'codex')))):
        reason, tail = 'picker', picker['text'].splitlines()
    elif dialog is not None:
        # A slash-command dialog (/mcp, /resume, /config ...), read as data: see claude_dialog.
        reason, tail = 'dialog', dialog['text'].splitlines()
    elif parse_screen(_has_input_hint, lines, entry['agent']):
        reason = 'prompt'
    elif (marker and not working and lines and not any(line.startswith(marker) for line in lines[-15:])
          and not (entry['agent'] == 'claude' and claude_shell_row(lines, claude_prompt_row(lines)))
          and not (entry['agent'] == 'codex' and codex_shell_rows(lines))):
        reason = 'no-input-box'
    key = entry['id']
    if not reason:
        # A redraw can drop the panel for one capture. Keep a shown panel's record a little while so it returns at once.
        with _attention_lock:
            seen = _attention_seen.get(key)
            if not read_only and seen and not (seen['shown'] and now - seen['last'] < ATTENTION_GRACE):
                _attention_seen.pop(key, None)
        return None
    # The cursor moves while the user answers; it must not restart the delay.
    text = '\n'.join(tail).strip('\n')
    fingerprint = menu_fingerprint or hashlib.sha256(
        ('permissions' if reason == 'permissions' else 'dialog\0' + dialog['title'] if reason == 'dialog' else
         'agy-panel\0' + agy_panel['name'] if agy_panel is not None else
         'command-center\0' + (center['state'] if center is not None else 'unread' if center_unread['kind'] == 'list'
                               else 'unread\0' + center_unread['kind']) if reason == 'command-center' else
         reason + re.sub(r'[>❯›]|\s+', '', text)).encode()).hexdigest()
    # Complete menu chrome and a recognized dialog can be read on the first capture, including after restart.
    immediate = reason in ('dialog', 'command-center') or agy_panel is not None or menu_fingerprint is not None
    # Another dialog is another card; a panel or menu that redraws keeps its record.
    found = {'id': fingerprint, 'text': text, 'reason': reason}
    if not read_only:
        with _attention_lock:  # The tab list and open pages read the same pane at the same time.
            seen = _attention_seen.get(key)
            if (not seen or seen['reason'] != reason or seen['fingerprint'] != fingerprint
                    and (not seen['shown'] or reason in ('dialog', 'command-center'))):
                seen = _attention_seen[key] = {'fingerprint': fingerprint, 'first': now, 'last': now, 'reason': reason,
                                               'shown': False, 'id': fingerprint}
                if not immediate:
                    return None
            if not immediate and not seen['shown'] and now - seen['first'] < ATTENTION_DELAY:
                return None
            # Once shown, a panel that redraws (a /usage panel fills in, a clock ticks) stays up and keeps its id.
            # A menu takes the new id, because a new question needs a fresh card.
            seen.update(fingerprint=fingerprint, last=now, shown=True, id=fingerprint if reason in ('menu', 'picker') else seen['id'])
            found['id'] = seen['id']
    if reason == 'menu':
        found['menu_verified'] = revision or False
        if revision:
            found.update(question=menu['question'], options=menu['options'])
            if 'window' in menu:
                found['window'] = menu['window']
            if menu.get('trust'):  # the Codex folder trust card (B1170): Tether shows it and answers only Back
                found['trust'] = dict(menu['trust'])
                found['options'] = [option for option in menu['options'] if option['id'] != 1]
        elif parsed := parse_screen(menu_question, parse_screen(menu_lines, lines), entry['agent']):
            found['question'] = parsed['question']
    elif reason == 'picker':
        found.update(picker)
    elif reason == 'panel':
        found['requiresResponse'] = False
        if agy_panel is not None:
            found['title'] = agy_panel['title']
            found['screenKeys'] = list(agy_panel['keys'])
    elif reason == 'dialog':
        found['requiresResponse'] = False
        found['dialog'] = dialog
    elif reason == 'command-center':
        found['requiresResponse'] = False
        if center is not None:
            found['center'] = center
        else:
            found['unread'] = center_unread  # {kind, message}: the refusal names the Codex version
    elif reason == 'permissions':
        found['requiresResponse'] = False
        found['permissions'] = permissions
    elif link:
        found['login'] = link
    if reason == 'picker' or found.get('menu_verified'):
        choice = parse_screen(choice_state.parse, styled_screen or screen, entry['agent'])
        if choice is not None:
            found['choice'] = choice
    if (entry['agent'] == 'claude' and (current := current or parse_screen(choice_state.ask_current, styled_screen or screen))
            and (not current['ellipsis'] or found.get('menu_verified'))):
        found['ask_current'] = current
    return found


_rollout_cache = {}  # transcript path -> file identity, read position and latest events
_busy_lock = threading.Lock()
_TURN_EVENTS = ('task_started', 'task_complete', 'turn_aborted')


def _rollout_read(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise OSError('Codex rollout shrank during the read')
    return data


def _rollout_lines_backward(stream, size, window):
    """Yield the unterminated tail (possibly empty), then complete lines in reverse order."""
    fragments = []
    while size:
        start = max(0, size - window)
        stream.seek(start)
        lines = _rollout_read(stream, size - start).split(b'\n')
        if len(lines) > 1:
            yield b''.join([lines[-1], *reversed(fragments)])
            fragments.clear()
            yield from reversed(lines[1:-1])
        fragments.append(lines[0])
        size = start
    yield b''.join(reversed(fragments))


def _rollout_event(line):
    if b'"event_msg"' not in line:  # fast skip; JSON escapes any quote inside a string value
        return None, None
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None, None
    if isinstance(record, dict) and record.get('type') == 'event_msg':
        payload = record.get('payload')
        if isinstance(payload, dict):
            info = payload.get('info')
            return payload.get('type'), info if isinstance(info, dict) and info else None
    return None, None


def codex_rollout_state(path, window=262144):
    """Return the last turn event and token usage info without parsing chat messages."""
    window = max(1, window)
    try:
        return _codex_rollout_state(path, window)
    except (OSError, TypeError, ValueError):
        return None, None


def _codex_rollout_state(path, window):
    with _busy_lock:
        cached = _rollout_cache.get(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb', buffering=0) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError('Codex rollout is not a regular file')
        identity = (info.st_dev, info.st_ino)
        # The cached offset ends at the last newline. The saved tail has already been read.
        offset = cached['offset'] + len(cached['partial']) if cached else 0
        if cached and identity == cached['identity'] and info.st_size == offset and info.st_mtime_ns == cached['modified']:
            return cached['last'], cached['usage_info']
        if cached and identity == cached['identity'] and info.st_size > offset:
            last, usage_info = cached['last'], cached['usage_info']
            stream.seek(offset)
            partial, remaining = cached['partial'], info.st_size - offset
            while remaining:  # bounded blocks: a large append must not be loaded at once
                block = _rollout_read(stream, min(window, remaining))
                remaining -= len(block)
                lines = (partial + block).split(b'\n')
                partial = lines.pop()
                for line in lines:
                    kind, usage = _rollout_event(line)
                    if kind in _TURN_EVENTS:
                        last = kind
                    elif kind == 'token_count' and usage is not None:
                        usage_info = usage
        else:
            backward = _rollout_lines_backward(stream, info.st_size, window)
            partial = next(backward)
            last = usage_info = None
            for line in backward:
                kind, usage = _rollout_event(line)
                if last is None and kind in _TURN_EVENTS:
                    last = kind
                elif usage_info is None and kind == 'token_count':
                    usage_info = usage
                if last is not None and usage_info is not None:
                    break
    with _busy_lock:
        # Another poll may have updated this path while the file was being read.
        if _rollout_cache.get(path) is cached:
            if cached is None and len(_rollout_cache) >= 64:
                _rollout_cache.pop(next(iter(_rollout_cache)))
            _rollout_cache[path] = dict(identity=identity, modified=info.st_mtime_ns, offset=info.st_size - len(partial),
                                        last=last, usage_info=usage_info, partial=partial)
    return last, usage_info


def codex_rollout_mark(path):
    """Mark the bound rollout's last complete line boundary and lifecycle state."""
    if not path:
        return None
    window = 262144
    try:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb', buffering=0) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError('Codex rollout is not a regular file')
            offset = 0
            if info.st_size:
                start = max(0, info.st_size - window)
                stream.seek(start)
                newline = _rollout_read(stream, info.st_size - start).rfind(b'\n')
                if newline == -1:
                    raise OSError('No complete Codex rollout line in the mark window')
                offset = start + newline + 1
            last, _ = _codex_rollout_state(path, window)
        return {'file': (info.st_dev, info.st_ino, offset), 'last': last}
    except (OSError, TypeError, ValueError):
        return {'file': None, 'last': None, 'error': True}


def codex_turn_since(path, mark, window=262144):
    """Veto a terminal reply on lifecycle evidence or a failed read of the marked rollout."""
    if mark is None:
        return False
    if mark.get('error') or mark['last'] == 'task_started':
        return True
    try:
        dev, ino, offset = mark['file']
        window = max(1, window)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb', buffering=0) as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (dev, ino)
                    or info.st_size < offset):
                return True
            stream.seek(offset)
            partial, remaining = b'', info.st_size - offset
            while remaining:
                block = _rollout_read(stream, min(window, remaining))
                remaining -= len(block)
                lines = (partial + block).split(b'\n')
                partial = lines.pop()
                for line in lines:
                    if _rollout_event(line)[0] in _TURN_EVENTS:
                        return True
        return b'"event_msg"' in partial
    except (OSError, TypeError, ValueError):
        return True


def transcript_busy(path, window=262144):
    """True when the last lifecycle event in a Codex rollout file is a started turn."""
    return codex_rollout_state(path, window)[0] == 'task_started'


def reflow_prompt(text):
    """Antigravity breaks its permission request at the pane width; join each paragraph back into one line and drop the
    rule lines and the lone 'Command' heading."""
    paragraphs, current = [], []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or RULE_LINE.match(stripped):
            if current:
                paragraphs.append(' '.join(current))
                current = []
        elif stripped != 'Command':
            current.append(stripped)
    if current:
        paragraphs.append(' '.join(current))
    return '\n'.join(paragraphs)


# Seconds a "waiting" status must hold. Longer than ATTENTION_DELAY, so a menu the screen parser knows wins,
# and a prompt just answered does not flash a card.
REGISTRY_SETTLE = ATTENTION_DELAY + 1


def waiting_approval(registry, now=None):
    """True when Claude Code's own session file says it waits on a permission: "permission prompt" in 2.1.x."""
    waiting_for = registry.get('waitingFor')
    if registry.get('status') != 'waiting' or not isinstance(waiting_for, str):
        return False
    if waiting_for not in ('permission prompt', 'sandbox request', 'worker request') and not waiting_for.startswith('approve'):
        return False
    changed = registry.get('statusUpdatedAt')
    now = time.time() if now is None else now
    return isinstance(changed, (int, float)) and now - changed / 1000 >= REGISTRY_SETTLE


def fresh_codex_screen(screen):
    """True on the start banner, including after /clear when Codex can still hold the old rollout."""
    lines = [line.strip() for line in screen.splitlines()]
    if not any('OpenAI Codex' in line for line in lines):
        return False
    return not any(line.startswith('•') for line in lines) and sum(line.startswith('›') for line in lines) <= 1


def _parse_screen(parser, *inputs):
    return parser(*inputs)


class _StatusScreen:
    """Last captured frame and last inputs/result for each pure status parser."""

    def __init__(self, identity, frame):
        self.identity = identity
        self.frame = frame
        self.results = {}
        self.lock = threading.Lock()

    def parse(self, parser, *inputs):
        with self.lock:
            previous = self.results.get(parser)
            if previous is not None and previous[0] == inputs:
                return previous[1]
            result = parser(*inputs)
            self.results[parser] = (inputs, result)
            return result


_STATUS_SCREENS = OrderedDict()
_STATUS_SCREENS_LOCK = threading.Lock()
_STATUS_SCREEN_LIMIT = 256


def _status_screen(entry, frame):
    pane = entry['id']
    identity = prompt_actions.identity(entry)
    with _STATUS_SCREENS_LOCK:
        memo = _STATUS_SCREENS.get(pane)
        if memo is None or memo.identity != identity or memo.frame != frame:
            memo = _STATUS_SCREENS[pane] = _StatusScreen(identity, frame)
        _STATUS_SCREENS.move_to_end(pane)
        if len(_STATUS_SCREENS) > _STATUS_SCREEN_LIMIT:
            _STATUS_SCREENS.popitem(last=False)
        return memo


def _screen_tasks(screen):
    import footer  # footer imports this module
    return footer.parse(screen)['tasks']


def live_status(entry, run=subprocess.run, *, on_screen=None, read_only=False):
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        import agy_acp
        return agy_acp.live_status(entry, run=run)
    styled_screen = None
    text_id = None
    trust = mcp = False
    try:
        if not entry.get('owner_pid') or not entry.get('writable'):
            status = {'state': 'Unavailable', 'approval': None}
        elif not detection_rules.available(entry['agent']):
            status = {'state': 'Unknown', 'approval': None}
        else:
            stamp = screen_stamp(entry) if entry['agent'] == 'claude' else None
            styled_screen = capture(entry, run, styled=True)
            # Memoize pure parsers. Live reads, side effects, and clock checks must run
            # on every sample, even while the visible frame holds still.
            parse_screen = _status_screen(entry, styled_screen).parse
            screen = parse_screen(prompt_actions.plain, styled_screen)
            if on_screen is not None:
                on_screen(screen)
            login_screen = login_capture(entry, screen, run, parse_screen=parse_screen)
            status = _live_status(entry, run, screen, login_screen=login_screen, styled_screen=styled_screen,
                                  parse_screen=parse_screen, read_only=read_only)
            if entry['agent'] == 'claude':
                status = ask_bridge.overlay(entry, status)
                ask = (status.get('attention') or {}).get('askBridge')
                if ((status['state'] == 'Approval' and status.get('approval'))
                        or (status['state'] == 'Input needed' and ask and ask.get('kind') not in ('ask', 'plan'))):
                    # The memoized card: a frame that holds still is parsed once (test_pane_status_memo).
                    card = parse_screen(_claude_approval, screen)
                    left = claude_auto_block(screen, card) if card else None
                    if left is not None:
                        status['autoBlock'] = {'left': left}
        text_id = (status.get('approval') or {}).get('id')
        if text_id and styled_screen is not None and entry['agent'] != 'claude':
            trust = bool((parse_screen(approval, screen) or {}).get('_trust'))
            mcp = (entry['agent'] == 'antigravity'
                   and bool((parse_screen(antigravity_approval, screen) or {}).get('_agy_mcp')))
    finally:
        if entry.get('agent') == 'claude':
            if not text_id:
                approval_identity.observe(entry, None)
        else:
            identifier = approval_identity.observe(entry, text_id or None, anchored=not trust)
    if styled_screen is None:
        return status
    # Callers can edit cards. Keep the memo's nested parser results private.
    if status.get('approval'):
        status['approval'] = deepcopy(status['approval'])
    if text_id and entry['agent'] != 'claude':
        status['approval']['id'] = identifier
        # agy draws the same MCP chooser for each call of a tool. The UIs, notifications and spoken alerts treat
        # text_id as one question, so each call gets its own: a choice must not carry into the next (B1360 r1 #4).
        status['approval']['text_id'] = prompt_actions.digest([text_id, identifier]) if mcp else text_id
        if entry['agent'] == 'antigravity' and trust:
            status['approval']['screenKeys'] = []
    if status.get('attention'):
        status['attention'] = deepcopy(status['attention'])
    if not read_only and (status.get('attention') or {}).get('reason') != 'command-center':
        if progress := login_progress(entry, login_screen, parse_screen=parse_screen):
            status['login_result'] = progress
    if entry['agent'] == 'claude':
        pending = _bind_approval(entry, parse_screen(_claude_approval, screen)) if text_id else None
        if pending:
            status['approval'].update({k: v for k, v in pending.items() if not k.startswith('_')})
        card = status.get('approval') or status.get('attention')
        if card and not card.get('askBridge'):
            kind, binding = screen_key_prompt(entry, styled_screen, run, parse_screen=parse_screen,
                                              login_screen=login_screen, dialog=card.get('dialog'))
            if kind == ('approval' if status.get('approval') else card['reason']):
                card.update(binding)
            if screen_stamp(entry) != stamp:
                card.pop('screenPrompt', None)
                card.pop('screenKeys', None)
                if status.get('approval'):
                    card.update(id=None, actionable=False)
        # Background work from Claude's footer line ("1 shell", "2 local agents"), so the session list can show it.
        status['tasks'] = list(parse_screen(_screen_tasks, screen))
        import claude_hooks
        # Scheduled jobs (CronCreate), so the tab list can mark a tab that wakes itself up.
        crons = claude_hooks.crons(entry, strict=True) if read_only else claude_hooks.crons(entry)
        status['crons'] = [{key: job[key] for key in ('id', 'label', 'every', 'next') if key in job} for job in crons]
    if entry['agent'] == 'codex':
        card = status.get('approval') or status.get('attention')
        # A trust card takes no raw key. A composer screen needs no binding, and its clock would break one.
        if (card and not card.get('trust') and not trust_screen(entry, styled_screen)
                and not parse_screen(codex_composer_ready, screen)):
            if codex_takes_keys(entry, styled_screen) and (binding := codex_screen_binding(entry, screen)):
                card['screenPrompt'] = binding
            else:  # no key button; a verified /model card keeps Cancel, which its menu revision binds
                card['screenKeys'] = ['Escape'] if codex_model_card(card) and card.get('menu_verified') else []
    if not read_only:
        try:
            fallback_recorder.observe(entry, status, styled_screen)
        except Exception:
            logging.getLogger(__name__).exception('Could not observe terminal fallback.')
    return status


# Characters that str.splitlines() treats as line ends besides '\n'. tmux capture-pane keeps them (tmux 3.4).
EXTRA_LINE_BREAKS = ('\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\x85', '\u2028', '\u2029')


def status_and_draft(entry, run=subprocess.run, *, capture_frame=None):
    """Read live status and the input draft from one styled frame, without changing the pane."""
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        import agy_acp
        return agy_acp.live_status(entry, run=run), None
    if not entry.get('owner_pid') or not entry.get('writable') or not detection_rules.available(entry['agent']):
        return {'state': 'Unknown'}, None
    folders, repo, branch, width = _idle_status_facts(entry, run)
    frame = capture(entry, run, styled=True) if capture_frame is None else capture_frame(entry, run)
    if any(separator in frame for separator in EXTRA_LINE_BREAKS):
        # The readers below mix str.splitlines() and split('\n'). With another separator their row numbers
        # disagree, and a draft row can be skipped. Refuse rather than read an empty draft.
        return {'state': 'Unknown', 'reason': 'line-separator'}, None
    # Sleep already checked transcript, registry, hook and task state before the send lock.
    screen_entry = {key: entry[key] for key in ('id', 'agent', 'agent_version') if key in entry}
    screen = prompt_actions.plain(frame)
    status = _live_status(screen_entry, run, screen, styled_screen=frame,
                          read_only=True, recover_history=False, screen_only=True)
    if entry['agent'] == 'claude':
        import footer
        status['tasks'] = footer.parse(screen)['tasks']
    if status['state'] != 'Idle' or status.get('attention'):
        return status if status['state'] != 'Idle' else dict(status, state='Input needed'), None
    if ((entry['agent'] == 'codex' and codex_screen_working(screen))
            or (entry['agent'] == 'claude' and _claude_interrupt_footer(screen))):
        return dict(status, state='Working'), None
    try:
        draft = _captured_draft(screen_entry, run, frame, read_only=True, _size_retry=False)
    except RuntimeError:
        return dict(status, state='Unknown'), None
    if not _idle_status_rows(entry['agent'], screen, folders, repo, branch, width):
        return dict(status, state='Unknown'), None
    return status, draft


INTERRUPT_HINT = 'esc to interrupt'
INTERRUPT_CUT = re.compile(r'\b(?:' + '|'.join(INTERRUPT_HINT[:end] for end in range(6, len(INTERRUPT_HINT) + 1))
                           + r')…\s*$', re.I)


def _claude_interrupt_footer(screen):
    # A quoted hint in chat or the draft does not belong to the footer.
    import footer

    lines = screen.splitlines()
    bounds = _claude_composer_bounds(lines, footer.input_anchor(lines))
    if bounds is None:
        return False
    for line in lines[bounds[1] + 1:]:
        hint = line.rsplit(' · ', 1)[-1].strip()
        if hint == INTERRUPT_HINT or INTERRUPT_CUT.fullmatch(hint):
            return True
    return False


TURN_DURATION = r'\d+[hms](?: \d+[hms]){0,2}'
# A model is one capitalised family word and a dotted version ("Opus 5.5", "Fable 5.2"), not a list of names.
CLAUDE_MODEL = r'[A-Z][a-z]+ \d+(?:\.\d+)*'
CLAUDE_EFFORT = r'(?:low|medium|high|xhigh|max)'
CLAUDE_VERSION = r'Claude Code v\d+\.\d+\.\d+'
CLAUDE_TURN_COMPLETE = re.compile(
    rf'[✻✶✽✢·*] (?:Baked|Brewed|Churned|Cogitated|Cooked|Crunched|Sautéed|Worked) for {TURN_DURATION}'
    # Claude 2.1.332 labels the time by age: "8:55 AM" today, "Wednesday 8:55 AM" within a week, and
    # "Wednesday, Nov 18, 8:55 AM" for older turns (Intl en-US weekday, month short, day numeric).
    r' · done (?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)(?: |, [A-Z][a-z]{2} \d{1,2}, ))?'
    r'\d{1,2}:\d\d [AP]M')
CLAUDE_IDLE_NOTICE = re.compile(
    rf' +[○◔◐◕●] {CLAUDE_EFFORT} · /effort'
    r"|\s+tmux focus-events off · (?:add 'set -g focus-events on' to ~/\.tmux\.conf and reattach for focus tracking"
    r'|add \'set -g focus-eve…)'
    # Claude 2.1.337 right-aligns a short key hint over its composer after a paste or a clear
    # (claude_2.1.337_input_draft/vim_hint.ansi).
    r'|\s+ctrl\+g to edit in Vim|\s+ctrl\+y to paste deleted text')
CLAUDE_RESTART_OUTPUT = re.compile(
    r'  ⎿\s+(?:Successfully updated from \d+\.\d+\.\d+ to version \d+\.\d+\.\d+'
    r'|SessionStart:resume says: Session charter loaded\.)')
CLAUDE_IDLE_STATUS = re.compile(rf'  {CLAUDE_MODEL} \| ctx \d+% \(\d+(?:\.\d+)?[kM]?/\d+(?:\.\d+)?[kM]?\)')
CLAUDE_IDLE_QUOTA = re.compile(r'(?:5h|7d) \d+%')
CLAUDE_IDLE_MODE = re.compile(
    r"  ⏵⏵ (?:auto mode|accept edits|don't ask) on \(shift\+tab to cycle\)(?: · (?:← for agents|← for …))?")

CODEX_TURN_COMPLETE = re.compile(
    # Codex 0.170 prefixes a turn from an earlier day with "%b %-d at " and one from an earlier year with "%b %-d, %Y at ".
    rf'  Worked for {TURN_DURATION} • (?:[A-Z][a-z]{{2}} \d{{1,2}}(?:, \d{{4}})? at )?\d\d:\d\d'
    r'|■ Conversation interrupted - use /feedback if something went wrong')
CODEX_BACKGROUND_ROW = re.compile(
    r'  (?:1 background terminal|(?:[2-9]|[1-9]\d+) background terminals) running · /ps to view · /stop to close')
# Codex 0.172.0 right-aligns a usage notice over its composer: "⚠ weekly limit: 25% left · /status", without the
# "· /status" tail in a narrow pane (codex_0.172.0_model/limit_notice_draft_120.ansi, limit_notice_draft_60.ansi).
CODEX_LIMIT_ROW = re.compile(r' +⚠ (?:weekly|5h|7d) limit: \d+(?:\.\d+)?% left(?: · /status)?')
CODEX_STARTUP = re.compile(r'  >_ OpenAI Codex \(v\d+\.\d+\.\d+\)')
# The complete settled logo in codex_0.170.0_restart/idle.ansi. The left margin changes with pane width.
CODEX_STARTUP_ART_ROWS = 17
CODEX_STARTUP_ART_SHA256 = 'f58a7b6c6e311096a01200ebcff7600ab22014dba05bccd9dd7258866221f49c'
# The model name ("GPT-6.2-Sol", "GPT-6.2 Sol"), then the effort and speed.
CODEX_IDLE_MODEL = re.compile(codex_efforts.MODEL_NAME +
                              r'(?: (?:default|' + codex_efforts.PATTERN + r'))?(?: (?:fast|ultrafast))?')
CODEX_IDLE_STATUS_FIELD = re.compile(
    r'No changes|\+\d+ -\d+|Ask for approval|Approve for me|granular'
    r'|Context \d+(?:\.\d+)?% (?:used|left)|(?:weekly|5h|7d) \d+(?:\.\d+)?% (?:used|left)')


def _idle_status_facts(entry, run):
    # Read facts before capture, so capture is the last screen read.
    try:
        cwd = procinfo.cwd(entry['owner_pid'])
    except OSError:
        cwd = ''
    agent = entry['agent']
    folders = set()
    home = str(Path.home())
    folder_paths = (cwd, entry.get('thread_cwd')) if agent == 'codex' else (cwd,)
    for path in folder_paths:
        if path and os.path.isabs(path):
            folders.add(path)
            if path == home or path.startswith(home + '/'):
                folders.add('~' + path[len(home):])
    repo, branch, width = '', '', 0
    if agent == 'claude' and os.path.isabs(cwd):
        repo = Path(cwd).name
        env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
        env.pop('GIT_DIR', None)
        env.pop('GIT_WORK_TREE', None)
        try:
            result = run(['git', '-C', cwd, 'rev-parse', '--show-toplevel', '--abbrev-ref', 'HEAD'],
                         capture_output=True, text=True, encoding='utf-8', errors='surrogateescape', env=env, timeout=1)
            parts = result.stdout.splitlines()
            if not result.returncode and len(parts) == 2 and os.path.isabs(parts[0]):
                repo, branch = Path(parts[0]).name, parts[1]
        except (OSError, subprocess.SubprocessError):
            pass
    elif agent == 'codex':
        try:
            result = run([paths.TMUX, 'display-message', '-p', '-t', entry['id'], '#{pane_width}'],
                         capture_output=True, text=True, timeout=1)
            if not result.returncode:
                width = int(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return folders, repo, branch, width


def _idle_value(field, fact, clipped=False):
    if not field or not fact:
        return False
    prefix = field.removesuffix('…')
    return field == fact or (clipped and bool(prefix) and prefix != field
                              and len(prefix) < len(fact) and fact.startswith(prefix))


def _claude_idle_status(row, repo, branch, width):
    fields = row.split(' | ')
    if not CLAUDE_IDLE_STATUS.fullmatch(' | '.join(fields[:2])):
        return False
    fields = fields[2:]
    for quota in ('5h ', '7d '):
        if fields and fields[0].startswith(quota) and CLAUDE_IDLE_QUOTA.fullmatch(fields[0]):
            fields.pop(0)
    clipped = 0 <= width - _terminal_columns(row) <= 2
    return len(fields) <= 2 and all(_idle_value(field, fact, clipped and index == len(fields) - 1)
                                    for index, (field, fact) in enumerate(zip(fields, (repo, branch))))


def _claude_idle_banner(rows, index, folders):
    directory = rows[index].removeprefix(' ▝▝   ▝▝   ')
    if index < 2 or directory == rows[index] or directory not in folders:
        return False
    return bool(
        re.fullmatch(rf' ▐▛███▛█   {CLAUDE_VERSION}', rows[index - 2])
        and re.fullmatch(rf'▝▜██████▀  {CLAUDE_MODEL} with {CLAUDE_EFFORT} effort · Claude Ultra', rows[index - 1])
        or index >= 3 and re.fullmatch(rf' +{CLAUDE_VERSION}', rows[index - 3])
        and re.fullmatch(rf' ▐▛███▛█   {CLAUDE_MODEL} with {CLAUDE_EFFORT} effort', rows[index - 2])
        and rows[index - 1] == '▝▜██████▀  Claude Ultra')


def _idle_status_rows(agent, screen, folders, repo, branch, width, *, codex_box=None):
    """Require a known turn boundary and known chrome around the verified composer."""
    lines = [line.rstrip() for line in screen.splitlines()]
    if agent == 'claude':
        import footer
        bounds = _claude_composer_bounds(lines, footer.input_anchor(lines))
        if bounds is None:
            return False
        top, bottom = bounds
        above = lines[:top]
        # A completed turn or the welcome banner ends the transcript.
        # A reply can stream with an ordinary composer, so an assistant bullet alone proves nothing.
        for index in range(len(above) - 1, -1, -1):
            row = above[index]
            if CLAUDE_TURN_COMPLETE.fullmatch(row) or _claude_idle_banner(above, index, folders):
                above = above[index + 1:]
                break
        else:
            return False
        # A recorded successful update can follow a completed turn.
        output = [row for row in above if row]
        if (len(output) >= 2 and output[0] == '❯ /restart' and 'Successfully updated from ' in output[1]
                and CLAUDE_RESTART_OUTPUT.fullmatch(output[1])):
            above = output[1:]
        if any(row and not (CLAUDE_IDLE_NOTICE.fullmatch(row) or CLAUDE_RESTART_OUTPUT.fullmatch(row))
               for row in above):
            return False
        below = [row for row in lines[bottom + 1:] if row]
        if below and _claude_idle_status(below[0], repo, branch, _terminal_columns(lines[bottom])):
            below = below[1:]
        return not below or len(below) == 1 and CLAUDE_IDLE_MODE.fullmatch(below[0]) is not None

    # Codex only (Antigravity has no strict idle check: Sleep refuses it and the chat card offers Open terminal).
    lines = codex_shell_rows(lines, width) or lines
    if codex_box is not None:
        start, end = codex_box
    else:
        start, end = max(i for i, row in enumerate(lines) if row.startswith('›')), None
    composer_end = _codex_composer_end(lines, start, width)
    lines = codex_unframed(lines, start, width)
    above = [row for row in lines[:start] if row]
    for _ in range(2):  # The usage notice and the background row can each sit above the composer.
        if above and (CODEX_BACKGROUND_ROW.fullmatch(above[-1]) or CODEX_LIMIT_ROW.fullmatch(above[-1])):
            above.pop()
    if not above:
        return False
    if not CODEX_TURN_COMPLETE.fullmatch(above[-1]):
        # At startup, the current Codex banner ends with its directory and optional braille logo.
        if len(above) >= CODEX_STARTUP_ART_ROWS + 2:
            art = '\n'.join(row.lstrip(' ') for row in above[-CODEX_STARTUP_ART_ROWS:])
            if hashlib.sha256(art.encode()).hexdigest() == CODEX_STARTUP_ART_SHA256:
                above = above[:-CODEX_STARTUP_ART_ROWS]
        if not (len(above) >= 2 and CODEX_STARTUP.fullmatch(above[-2])
                and above[-1].startswith('     ') and above[-1][5:] in folders):
            return False
    if end is None:
        end = composer_end
    below = [row for row in lines[end + 1:] if row]
    # A goal label: Codex starts the next turn of a goal by itself, so the tab only looks idle between two turns (B1815).
    if any(CODEX_QUEUE_HINT.match(codex_without_plan(row)) or CODEX_STREAMING.match(row) or CODEX_GOAL.match(row)
           or INTERRUPT_CUT.fullmatch(row.strip()) for row in below):
        return False
    below = [row[2:] for row in below]
    if lines[start].startswith('»') and below and below[0] == 'U L T R A':
        below.pop(0)
    # The final hint row was verified by the composer reader. Validate the preceding model and fields,
    # allowing Codex to break a path at '/' or '-' or wrap a field between words.
    if len(below) <= 1:
        return True
    status_rows = below[:-1]
    # Codex can clip its third native status row at a separator. Require the exact layout seen at the pane width.
    if (len(status_rows) == 3 and status_rows[-1].endswith(' ·…')
            and _terminal_columns(status_rows[-1]) + 5 == width):
        status_rows[-1] = status_rows[-1].removesuffix(' ·…')
    status = status_rows[0]
    for row in status_rows[1:]:
        status += ('' if status.endswith(('/', '-')) else ' ') + row
    model, *fields = re.split(r' ·\s*', status)
    if not CODEX_IDLE_MODEL.fullmatch(model):
        return False
    if fields and fields[0] in folders:
        fields = fields[1:]
    return bool(fields) and all(CODEX_IDLE_STATUS_FIELD.fullmatch(field) for field in fields)


CLAUDE_SPINNER = detection_rules.pattern('claude', 'SPINNER')
def _cut_of(text):
    """A pattern for any start of text, also none of it: a narrow pane cuts a notice there and adds "…"."""
    pattern = ''
    for char in reversed(text):
        pattern = f'(?:{re.escape(char)}{pattern})?'
    return pattern


# One-line notices Claude 2.1.358 shows under or right of the mode row. None takes a key.
_CLAUDE_NOTICE = (r'tmux focus-events off ·(?: .*|…)|[○◔◐◕●] (?:low|medium|high|xhigh|max) · /effort'
                  r'|ctrl\+g to edit in \S+|ctrl\+y to paste deleted text'
                  r"|You've used \d+% of your(?: (?:[\w-]+ )+limit(?: ·(?: .*|…))?|[\w -]*…)")
# The same notices cut short, as seen only before a draft label.
_CUT_NOTICE = '(?:' + '|'.join(
    [_cut_of('tmux focus-events off'), _cut_of('ctrl+y to paste deleted text'), _cut_of('ctrl+g to edit in '), r'ctrl\+g to edit in \S*']
    + ['[○◔◐◕●]' + _cut_of(f' {level} · /effort') for level in ('low', 'medium', 'high', 'xhigh', 'max')]) + ')…'
# A stash adds "draft stashed", and briefly "draft restored"; both can show at once (B1731). The labels stand alone or
# after a notice, with as little as one space in front.
_DRAFT_NOTICE = r'draft (?:stashed|restored)(?: · draft (?:stashed|restored))*'
CLAUDE_FOOTER_NOTICE = re.compile(rf'(?:^\s*|\s{{3,}})(?:{_CLAUDE_NOTICE})$'
                                  rf'|(?:^\s*|\s+)(?:(?:(?:{_CLAUDE_NOTICE}|{_CUT_NOTICE}) )?· )?{_DRAFT_NOTICE}$')


def _claude_composer_bounds(lines, anchor):
    if anchor is None:
        return None
    # The bottom border is an unindented, dashes-only row as wide as the top border. Claude indents draft rows,
    # so a "─────" typed in the draft is not it.
    width = _terminal_columns(lines[anchor - 1].rstrip())
    bottom = next((index for index in range(anchor + 1, len(lines)) if lines[index].rstrip()
                   and not lines[index].rstrip().strip('─') and _terminal_columns(lines[index].rstrip()) == width), None)
    return (anchor - 1, bottom) if bottom is not None else None


def _claude_status_row(lines, index, top):
    """Join a status row that a narrow pane breaks inside its bracket (three rows at 40 columns, Claude 2.1.358)."""
    row = lines[index].rstrip()
    for following in lines[index + 1:min(index + 4, top)]:
        if '(' not in row or ')' in row or not following.strip():
            break
        row += ('' if row.endswith('(') else ' ') + following.strip()
    return row


def claude_screen_working(plain_screen, styled=None):
    """Read Claude's status area. Return None when the input box is hidden.
    styled: the same frame with colours; a shell-mode box must then also match its colours (claude_shell_row)."""
    import footer  # footer imports this module

    lines = plain_screen.splitlines()
    anchor = footer.input_anchor(lines)
    if (styled is not None and anchor is not None and CLAUDE_SHELL_ROW.match(lines[anchor])
            and not claude_shell_row(lines, anchor, styled)):
        return None
    bounds = _claude_composer_bounds(lines, anchor)
    if bounds is None:
        return None
    # The status poll uses the spinner. The stricter Sleep screen check also examines the footer.
    top, _ = bounds
    for index in range(top - 1, max(0, top - 40) - 1, -1):
        if lines[index].startswith(('● ', '❯ ')):
            break
        if CLAUDE_SPINNER.match(_claude_status_row(lines, index, top)):
            return True
    return False


def claude_stop_frame(styled):
    """The styled frame without the IDE context in the mode row. Only Stop uses it: no capture shows this part, so the
    mode switch refuses it (footer.mode_screen)."""
    rows = styled.splitlines()
    plain = [ANSI_SGR.sub('', row).rstrip() for row in rows]
    rule = next((i for i in reversed(range(len(rows))) if plain[i].startswith('─')), len(rows))
    for index in range(rule + 1, len(rows)):
        shown = CLAUDE_FOOTER_NOTICE.sub('', plain[index])  # first: a notice right of the context has its own " · "
        row = re.sub(r' · ⧉ [^·…]*(?= · |$)', '', shown)  # an open file or selected lines
        if row != shown:
            rows[index] = row
    return '\n'.join(rows)


REVERSE_VIDEO = re.compile(r'\x1b\[(?:\d;)*7(?:;\d)*m')


def _claude_footer_rows(styled):
    """(styled row, plain row) for each row under Claude's input box."""
    rows = styled.splitlines()
    plain = [ANSI_SGR.sub('', row).rstrip() for row in rows]
    rule = next((i for i in reversed(range(len(rows))) if plain[i].startswith('─')), len(rows))
    return list(zip(rows, plain))[rule + 1:]


def _claude_pill_focused(below):
    return any(text.startswith(('  ⏵', '  ⏸')) and (' · enter to view' in text or REVERSE_VIDEO.search(row))
               for row, text in below)


def claude_footer_focus(styled):
    """'pill' or 'row' when a control under Claude's input box has the keys, so that Escape only leaves it (B1700).
    'agent view' when the screen shows a background agent's own chat, whatever has the keys there: its spinner and its
    Escape belong to that agent, not to the main turn (B1704). '' when the main chat's input box has the keys.
    Claude draws the focused tasks pill in reverse video. Its text alone is not enough: a draft hides "enter to view
    tasks" and a narrow pane cuts it. A selected agent bar row starts with "❯". In the agent view "main" is hollow."""
    below = _claude_footer_rows(styled)
    if any(re.fullmatch(r'[❯ ] ◯ main', text) or text.startswith(('  ⏵', '  ⏸')) and ' · esc to stop' in text
           for _, text in below):
        return 'agent view'
    if any(re.match(r'❯ [●◯] ', text) for _, text in below):
        return 'row'
    return 'pill' if _claude_pill_focused(below) else ''


def _agent_view_focus(styled):
    """What has the keys in a background agent's own chat, as (place, number of agent bar rows): 'box', 'pill', or how
    many rows the selected row is below "main" (0: "main" itself). None when this is not that chat with "main" first."""
    below = _claude_footer_rows(styled)
    bar = [text for _, text in below if re.match(r'[❯ ] [●◯] ', text)]
    if not bar or bar[0] not in ('❯ ◯ main', '  ◯ main'):
        return None
    selected = [index for index, text in enumerate(bar) if text.startswith('❯')]
    if len(selected) > 1:
        return None
    return selected[0] if selected else 'pill' if _claude_pill_focused(below) else 'box', len(bar)


def claude_replying(entry, styled, run=subprocess.run):
    """Whether Claude writes reply text now, when no spinner row shows it (B1290). Only Stop asks, just before Escape.
    Two sources must agree. The screen: the verified prompt footer, so the agent bar, the tasks pill or a dialog that
    takes Escape is refused. It must show "esc to interrupt". Claude hides that hint behind a draft; then the reply
    itself must reach the box, with no "✻ Baked for…", "∷ Interrupted" or other row under it. The session registry,
    read after the frame: this conversation is busy, and not only waiting for a background agent."""
    import footer  # footer imports this module

    lines = prompt_actions.plain(styled).splitlines()
    if claude_screen_working('\n'.join(lines), styled) is not False:
        return False
    try:  # the draft in this same frame; it also refuses an approval, a picker and an open question
        draft = _captured_draft(entry, run, styled, read_only=True, _size_retry=False)
    except RuntimeError:
        return False
    row = footer.input_anchor(lines)
    hinted = False
    if not CLAUDE_SHELL_ROW.match(lines[row]):  # claude_screen_working verified a shell box and its footer
        shown = footer.mode_screen(styled)
        mode, *actions = (shown.get('mode_row') or '').split(' · ')
        # mode_screen knows every part of the row; the last one can be cut at the pane edge ("esc to interru…").
        hinted = any(action.startswith('es') for action in actions)
        # "enter to view tasks": the tasks pill has the keys. Without the hint, a cut part can hide that text.
        if (not mode or any(action.startswith('en') for action in actions)
                or not hinted and shown.get('mode_cut')):
            return False
    if not hinted:
        if not any(draft) and len(draft) < 2:  # blank rows are a draft too
            return False
        above = next((line for line in reversed(lines[:row - 1])
                      if line.strip() and (not line.startswith('  ') or line.startswith('  ⎿'))), None)
        # None: a long reply fills the screen, and its "●" row is above it.
        if above is not None and not above.startswith('● '):
            return False
    registry, unreadable = claude_registry_read(entry)
    return (not unreadable and bool(entry.get('thread')) and registry.get('sessionId') == entry['thread']
            and claude_hooks.claude_busy(entry, registry))


# The hint row while a draft is typed mid-turn, and the Plan mode label Codex adds to any hint row.
CODEX_QUEUE_HINT = re.compile(r'^  tab to queue message(?=\s{2,}⚠|$)')
# Codex 0.177.3 and 0.180.0 put the label on the right, with the warnings after it, and one space can be all that
# separates it from the hint (rust-v0.177.3 passive_hints.rs; fixtures codex_*_plan_mode/; B1699). While a draft is
# typed the label is alone, with its cycle hint or a warning. Earlier versions join it to the hint with " · ".
_PLAN_LABEL = r'Plan mode(?: \([^)]*to cycle\))?'
_PLAN_WARNING = r' · ⚠ \d+ (?:warnings? · f2 to view|· f2)'
CODEX_PLAN_MODE = re.compile(rf'(?<=\S) · {_PLAN_LABEL}(?=\s{{2,}}⚠|$)'  # joined to the hint
                             rf'|^  {_PLAN_LABEL}(?=\s{{2,}}⚠|$)'  # joined, the whole hint
                             rf'|(?<=[^ ·]) +{_PLAN_LABEL}(?:{_PLAN_WARNING})?$'  # on the right of a hint
                             r'|^ {3,}Plan mode \([^)]*to cycle\)$'  # alone on the right
                             rf'|^ {{2,}}{_PLAN_LABEL}{_PLAN_WARNING}$')
# Alone and bare on the right, the label is all that an open popup or a disabled composer leaves on the hint row.
# It proves nothing: codex_input_box skips the row only where an open slash menu can hide the hint.
CODEX_PLAN_BARE = re.compile(r'^ {3,}Plan mode$')


# With status_line = [] Codex 0.177.3 and 0.180.0 show the context on the right of the hint row, before any warnings
# (right_footer_line_with_context in chat_composer.rs; fixtures codex_*_empty_status/; B1692). At 40 columns the warnings
# lose their key.
CODEX_CONTEXT_LEFT = re.compile(r'(?: ·)? +\d{1,3}% context left(?: · ⚠ (\d+)(?: warnings?)?(?: · f2(?: to view)?)?)?$')


# While Codex 0.177.3 and 0.180.0 stream reply text, no "Working" row is on the screen and the hint row holds this key
# instead: after the agents hint, after the queue hint of a draft, or alone when a narrow row drops the agents hint
# (stream_interrupt_key in passive_hints.rs; fixtures codex_*_streaming/; B1694). Vim insert mode says "twice". The whole
# row must match: on the right only the Plan mode label, the context and the warnings, in that order.
_STREAM_CONTEXT = r'\d{1,3}% context left'
_STREAM_WARNING = r'⚠ \d+(?: warnings? · f2 to view| · f2)?'
# A /goal has its label in the place of the Plan mode label, in one of these forms, which Codex never shortens
# (goal_status_indicator_line in footer.rs, goal_display.rs; fixtures codex_*_goal/; B1815). It gives the time used, or
# the tokens used and the budget.
_GOAL_TIME = r'(?:\d+[smh]|\d+h \d+m|\d+d \d+h \d+m)'
_GOAL_TOKENS = r'\d+(?:\.\d+)?[KMBT]?'
_GOAL_LABEL = (rf'(?:Pursuing goal(?: \((?:{_GOAL_TIME}|{_GOAL_TOKENS} / {_GOAL_TOKENS})\))?'
               r'|Goal (?:paused|stalled|hit usage limits) \(/goal resume\)'
               rf'|Goal unmet \({_GOAL_TOKENS} / {_GOAL_TOKENS} tokens\)|Goal abandoned'
               rf'|Goal achieved(?: \((?:{_GOAL_TIME}|{_GOAL_TOKENS} tokens)\))?)')
CODEX_STREAMING = re.compile(r'^  (?:(← for agents|tab to queue(?: message)?) · )?esc (?:twice )?to interrupt'
                             rf'(?: +((?:(?:Plan mode|{_GOAL_LABEL})(?: · {_STREAM_CONTEXT})?|{_STREAM_CONTEXT})'
                             rf'(?: · {_STREAM_WARNING})?|{_STREAM_WARNING}))? *$')
# The whole hint row with a goal label: the hint on the left, if any, the warning count, and "f2" if the row shows it.
CODEX_GOAL = re.compile(rf'^(  \S.*?)? +{_GOAL_LABEL}(?: · {_STREAM_CONTEXT})?'
                        r'(?: · ⚠ (\d+)( warnings? · f2 to view| · f2)?)?$')

# The whole row of a draft with the short queue hint and no interrupt key: alone, with the warnings, or with the Plan
# mode label. Codex shortens the hint when the row is too narrow (Hints::fit in passive_hints.rs; fixtures
# codex_*_plan_streaming/; B1817).
CODEX_SHORT_QUEUE = re.compile(rf'^  tab to queue(?: +Plan mode(?: · {_STREAM_CONTEXT})?(?: · ⚠ (\d+)(?: · f2)?)?'
                               r'| +⚠ (\d+)(?: · f2)?)?$')


def codex_without_interrupt(row):
    """The hint row without the interrupt key that Codex shows there while it streams text: the row it draws while a tool
    runs. Beside the key, a narrow row shortens the warnings to their count and the queue hint to "tab to queue". Only a
    read that accepts a working turn may use this: the idle guards (read_only) must refuse the row."""
    found = CODEX_STREAMING.match(row)
    if not found:
        return row
    left = 'tab to queue message' if (found[1] or '').startswith('tab') else '← for agents'
    right = re.sub(r'(⚠ \d+)$', r'\1 · f2', found[2] or '')
    return f'  {left}' + (f'  {right}' if right else '')


def codex_without_context(row):
    """The hint row without the context that Codex shows there when its status line is empty: the row it draws with a
    status line. Only a draft or an open popup leaves the context alone. That gives a blank row and proves nothing."""
    found = CODEX_CONTEXT_LEFT.search(row)
    if not found:
        return row
    left = row[:found.start()]
    if left == '  tab to queue':  # The short queue hint at 40 columns.
        left += ' message'
    warnings = f'⚠ {found[1]} · f2' if found[1] else ''
    return left + (' · ' if found[0].startswith(' ·') else '  ') * bool(warnings) + warnings


def codex_without_goal(row):
    """The hint row without its goal label and the context, as Codex draws it with no goal, and with the full queue hint
    in place of the short one. Beside a label, a narrow row shortens the warnings and the queue hint. A label with no
    key on the row stays: an open popup or a disabled composer leaves the same row (_codex_narrow_goal,
    _codex_blank_hint). The idle guards must refuse every label."""
    found = CODEX_GOAL.match(row)
    if found and (found[1] or found[3]):
        row = (found[1] or '  ← for agents') + (f'  ⚠ {found[2]} · f2' if found[2] else '')
    # A long label and the short queue hint do not fit together: Codex drops the label and keeps the short hint.
    if found := CODEX_SHORT_QUEUE.match(row):
        count = found[1] or found[2]
        row = '  tab to queue message' + (f'  ⚠ {count} · f2' if count else '')
    return row


def codex_without_plan(row):
    """The hint row without its interrupt key (codex_without_interrupt), its goal label (codex_without_goal), its context
    (codex_without_context) and its Plan mode label. A row with nothing left of the label becomes the usual hint."""
    row = codex_without_context(codex_without_goal(codex_without_interrupt(row)))
    found = CODEX_PLAN_MODE.search(row)
    if not found:
        return row
    return (row[:found.start()] if found.start() else '  ← for agents') + row[found.end():]


# A draft that starts with "!" is a shell command: Codex 0.172.0 to 0.180.0 draw the marker as a bold red "!", take the
# "!" out of the text, and put "Shell mode" on the right of the hint row (rust-v0.177.3 chat_composer.rs and
# passive_hints.rs; fixtures codex_*_shell_mode/; B1287). The agents hint never shows then, so the left is blank or holds
# the keys of a working turn. The whole row must match; a row with a Vim or an IDE label stays unverified.
CODEX_SHELL_ROW = re.compile(r'!(?: |$)')
CODEX_SHELL_HINT = re.compile(r'^(  (?:tab to queue(?: message)?(?: · esc (?:twice )?to interrupt)?'
                              r'|esc (?:twice )?to interrupt))?'
                              rf' +Shell mode(?: · ({_PLAN_LABEL}|{_GOAL_LABEL}))?'
                              r'(?: · ⚠ (?:(\d+ warnings?) · f2 to view|(\d+)(?: · f2)?))?$')


def codex_shell_rows(lines, width=None):
    """The plain rows with the usual marker and the usual hint in place of the shell-mode ones, or None when the last
    marker row is not a shell row that its label proves. The rows keep their numbers. The caller still checks the frame
    and the footer. width: the measured pane width; the label row ends one column before the right edge."""
    start = next((i for i in range(len(lines) - 1, -1, -1)
                  if lines[i].startswith(PROMPT_MARKERS['codex']) or CODEX_SHELL_ROW.match(lines[i])), None)
    last = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip()), None)
    if start is None or not lines[start].startswith('!') or last == start:
        return None
    hint = lines[last].rstrip()
    found = CODEX_SHELL_HINT.match(hint)
    if not found or width is not None and len(hint) != width - 1:
        return None
    label, full, short = found.group(2, 3, 4)
    warnings = f'⚠ {full} · f2 to view' if full else f'⚠ {short} · f2' if short else ''
    right = ' · '.join(filter(None, (label, warnings)))
    lines = list(lines)
    lines[start] = '›' + lines[start][1:]
    lines[last] = ('  tab to queue message' if found[1] else '  ← for agents') + (f'  {right}' if right else '')
    return lines


CODEX_WORKING = re.compile(r'^(?:[•◦]\s+)?Working(?:\s|…|$)'
                           r'|^(?:[•◦]\s+.*\b|\s*)esc to interrupt\b'
                           r'|^[•◦]\s+.*\(\d+(?:m \d+)?s\b', re.I)


def codex_screen_working(plain_screen):
    """Read the status area of the current composer after the latest turn boundary."""
    lines = plain_screen.splitlines()
    lines = codex_shell_rows(lines) or lines
    start = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith('›')), len(lines))
    for line in reversed(lines[start + 1:]):
        if (CODEX_QUEUE_HINT.match(codex_without_plan(line)) or CODEX_STREAMING.match(line)
                or INTERRUPT_CUT.fullmatch(line.strip())):
            return True
    for line in reversed(lines[:start]):
        if line.startswith(('›', '■ Conversation interrupted')) or re.match(r'^  Worked for .+ • \d\d:\d\d\s*$', line):
            break
        if (CODEX_WORKING.match(line) or INTERRUPT_CUT.fullmatch(line.strip())
                or (line.startswith(('• ', '◦ ')) and INTERRUPT_CUT.search(line))):
            return True
    return False


def _codex_rule(row):
    return bool(row) and row[0] == '─' and not row.rstrip().strip('─')


def _codex_box_row(row):
    """An unindented row that starts with a box-drawing character (U+2500 to U+257F): a rule of any shape, such as one
    with a corner. Next to the composer, only the exact frame (codex_frame) may hold one (B1323 review r3 #1)."""
    return bool(row) and '\u2500' <= row[0] <= '\u257f'


def codex_frame(lines, start, width=None):
    """The (top, bottom) rows of the rules that Codex 0.177.3 draws as its composer's top and bottom padding rows when
    it cannot read the terminal background, as in tmux (rust-v0.177.3 chat_composer.rs: Borders::TOP | Borders::BOTTOM
    when user_message_style() has no background; fixtures codex_0.177.3_composer/), or None.
    Only the exact frame counts: an unindented rule directly above the prompt marker at start, and the same rule below
    the input, whose rows are blank or indented. The rules span the pane: width columns when the caller measured the
    pane, else at least the widest row on the screen."""
    if not start or start >= len(lines) or not _codex_rule(lines[start - 1]):
        return None
    rule = lines[start - 1].rstrip()
    if (len(rule) != width if width is not None
            else len(rule) < max(_terminal_columns(row.rstrip()) for row in lines)):
        return None
    for index in range(start + 1, len(lines)):
        row = lines[index].rstrip()
        if row == rule:
            return start - 1, index
        if row and not row.startswith(' '):
            return None
    return None


def codex_frame_state(lines, start, width=None):
    """The one check of the composer frame (B1323). (top, bottom): the exact frame (codex_frame). (): no rule touches
    the composer, the 0.172.0 layout. None: a rule is present but is not the exact frame (a rule above the prompt
    that does not span the pane or has no matching rule below, an unindented rule below the prompt, or a rule of
    another shape, such as one that ends in a corner: _codex_box_row), so every
    reader and every key path refuses at once, before any legacy or narrow fallback.
    width: the pane width from the same capture. Paths that press keys must pass it."""
    if start is None or start >= len(lines):
        return None
    if frame := codex_frame(lines, start, width):
        return frame
    if (start and _codex_box_row(lines[start - 1])) or any(_codex_box_row(row) for row in lines[start + 1:]):
        return None
    return ()


def codex_unframed(lines, start=None, width=None):
    """A copy of lines with the composer frame's two rules blank, the 0.172.0 layout (codex_frame); start defaults to
    the last prompt marker. Without the exact frame, return lines unchanged."""
    if start is None:
        start = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith(PROMPT_MARKERS['codex'])), None)
    frame = codex_frame(lines, start, width)
    if frame is None:
        return lines
    unframed = list(lines)
    for index in frame:
        unframed[index] = ''
    return unframed


def _codex_composer_end(lines, start, width=None):
    """The row after the input: the closing rule of a framed composer, else the first blank row."""
    if frame := codex_frame(lines, start, width):
        return frame[1]
    return next((i for i in range(start + 1, len(lines)) if not lines[i].strip()), len(lines))


def _codex_hint(row, *, warnings_only=False):
    """Map the footer's last row to the usual hint: a row of warnings only (Codex 0.177.3 drops the hint when warnings
    fill the row), and unless warnings_only, the queue hint and the Plan mode label."""
    hint = codex_without_context(row) if warnings_only else codex_without_plan(row)
    if not warnings_only:
        hint = CODEX_QUEUE_HINT.sub('  ← for agents', hint)
    return '  ? for shortcuts' if _CODEX_WARNINGS_ONLY.fullmatch(hint) else hint


def _codex_hint_mapped(lines, end, **options):
    """lines with the last footer row after end mapped by _codex_hint."""
    last = next((i for i in range(len(lines) - 1, end, -1) if lines[i].strip()), None)
    if last is None:
        return lines
    lines = list(lines)
    lines[last] = _codex_hint(lines[last], **options)
    return lines


# A history view scrolled with the wheel, or one Escape on an empty composer, changes only the hint row (B1645,
# fixtures codex_0.177.3_scrolled/). Only the exact read that decides a close accepts these rows. No key may rest on
# them: a send first returns the view to the latest row (_codex_to_latest).
CODEX_SCROLLED_HINT = re.compile(r'  (?:New(?: activity)? · )?(?:enter/)?esc latest(?: · \? shortcuts)?'
                                 r'(?:\s+⚠ \d+(?: warnings?)?(?: · f2(?: to view)?)?)?')
CODEX_VIEW_HINT = re.compile(f'{CODEX_SCROLLED_HINT.pattern}|  esc again to edit previous message')


# Codex 0.177.3 draws this pill above its box while its view is off the latest row, shorter on a narrow pane
# (fixtures codex_0.177.3_scrolled/).
CODEX_LATEST_ROW = re.compile(r' *(?:New(?: activity)? · )?(↓)(?: Back to bottom| Bottom)?(?: · esc)? *')
CODEX_LATEST_WAIT = 1


def _codex_latest_pill(styled, width):
    '''The (column, row), from 1, of the "Back to bottom" pill on a scrolled screen that is verified as a whole, else
    None: the composer with its frame, the scrolled view's footer, and the coloured pill right above the box.
    The rewind browser and the "esc again" hint fail the footer check.'''
    raw = styled.removesuffix('\n').split('\n')
    lines = [ANSI_SGR.sub('', row) for row in raw]  # split('\n'): one row of the pane each, for the row number.
    start = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith(PROMPT_MARKERS['codex'])), None)
    if start is None or width is None or approval('\n'.join(lines), agent='codex'):
        return None
    frame = _codex_draft_frame(lines, raw, start, width)
    if not frame or not frame[0]:
        return None
    row = frame[0] - 1
    match = CODEX_LATEST_ROW.fullmatch(lines[row])
    if not match or '\x1b[38;' not in raw[row]:  # Chat text above the box has no such colour.
        return None
    last = next(i for i in range(len(lines) - 1, -1, -1) if lines[i].strip())
    hint = codex_without_plan(lines[last]).rstrip()
    if last <= frame[1] or not CODEX_SCROLLED_HINT.fullmatch(hint):
        return None  # An unscrolled screen can show a coloured arrow above the box too.
    footed = list(lines)
    footed[last] = '  ? for shortcuts'
    if codex_composer_row(footed, width) != start:
        return None
    return match.start(1) + 1, row + 1


def _codex_to_latest(entry, run, styled, width):
    '''Click the "Back to bottom" pill, for a send (B1786). A click submits nothing and keeps the draft. tmux checks the
    mouse mode and sends the click in one command, so the report cannot reach a program that would type it. Returns
    True after a click.'''
    if not (at := _codex_latest_pill(styled, width)) or not re.fullmatch(r'%\d+', entry['id']):
        return False
    verify(entry, run)
    report = f'\x1b[<0;{at[0]};{at[1]}M\x1b[<0;{at[0]};{at[1]}m'.encode()
    keys = ' '.join(f'{byte:02x}' for byte in report)
    ready = ('#{&&:#{==:#{pane_in_mode},0},#{&&:#{alternate_on},#{&&:#{mouse_any_flag},#{mouse_sgr_flag}}}}')
    return run([paths.TMUX, 'if-shell', '-F', '-t', entry['id'], ready,
                f"send-keys -t {entry['id']} -H {keys} ; display-message -p clicked", 'display-message -p skipped'],
               check=True, capture_output=True, text=True, timeout=5).stdout.strip() == 'clicked'


def _codex_follow_latest(entry, run, read):
    '''read() -> (styled, width, cursor). For a send's entry (codex_follow_latest), return the view to the latest row
    first. A pill that stays leaves the scrolled screen, which the caller's read refuses.'''
    styled, width, cursor = read()
    if entry.get('codex_follow_latest') and _codex_to_latest(entry, run, styled, width):
        redrawn_by = time.monotonic() + CODEX_LATEST_WAIT
        while True:
            time.sleep(.05)
            styled, width, cursor = read()
            if not _codex_latest_pill(styled, width) or time.monotonic() >= redrawn_by:
                break
    return styled, width, cursor


def codex_composer_row(lines, width=None):
    """Return the row of Codex's last prompt marker ("›", "»" in Ultra mode, or "!" in shell mode) if the footer
    verifies it. width: the measured pane width, which a framed composer's rules must span (codex_frame)."""
    lines = codex_shell_rows(lines, width) or lines
    start = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith(PROMPT_MARKERS['codex'])), None)
    if start is None:  # a menu ("› 1. Yes") has its own footer, so codex_input_box refuses it
        return None
    if codex_frame_state(lines, start, width) is None:
        return None  # a rule that is not the exact frame, or one that does not span the pane
    end = _codex_composer_end(lines, start, width)
    lines = _codex_hint_mapped(codex_unframed(lines, start, width), end)
    return start if codex_input_box(lines, start, end) else None


def codex_composer_start(styled, width):
    """The composer row that codex_composer_row verified with the frame bound to the measured pane width, or None."""
    styled = _codex_shell_screen(styled, width) or styled
    lines = ANSI_SGR.sub('', _codex_narrow_goal(styled, width)).splitlines()
    start = codex_composer_row(lines, width)
    if start is not None and (lines[start].startswith('!')  # The words of shell mode without its colours.
                              or width is None and codex_frame_state(lines, start)):
        return None
    return start


def codex_verified_capture(entry, run=subprocess.run):
    """One fresh capture for a Codex key path (B1323): (styled, lines, start, width). start is the composer row that
    codex_composer_row verified with the frame bound to the pane width of this same capture, or None. A frame
    without a measured width is None too: no key may rest on rules whose width nobody checked."""
    styled, width = capture_with_width(entry, run)
    return styled, ANSI_SGR.sub('', styled).splitlines(), codex_composer_start(styled, width), width


def codex_composer_ready(plain_screen):
    """Verify Codex's composer by its prompt marker and footer."""
    return codex_composer_row(plain_screen.splitlines()) is not None


CLAUDE_BACKGROUND_STATUSES = frozenset({'shell', 'monitor'})


def claude_registry(entry):
    path = entry.get('registry')  # Claude has no registry before its first conversation.
    if path:
        try:
            registry = json.loads(Path(path).read_text())
            if isinstance(registry, dict):
                return registry
        except (OSError, ValueError):
            pass
    return {}


_DEFAULT_CLAUDE_REGISTRY = claude_registry


def claude_registry_read(entry):
    """(registry, unreadable) for a Claude entry. unreadable is True when discovery flagged a failed read, the
    named registry cannot be read as a JSON object, or the process's registry file exists and cannot be read (B1372)."""
    if claude_registry is not _DEFAULT_CLAUDE_REGISTRY:
        registry = claude_registry(entry)
        return (registry, False) if isinstance(registry, dict) else ({}, True)
    if entry.get('registry_unreadable'):
        return {}, True
    path = entry.get('registry')
    if path:
        try:
            registry = json.loads(Path(path).read_text())
            if isinstance(registry, dict):
                return registry, False
        except (OSError, ValueError):
            pass
        return {}, True
    owner = entry.get('owner_pid')
    if type(owner) is int and owner > 0:
        fallback = paths.HOME / '.claude/sessions' / f'{owner}.json'
        try:
            registry = json.loads(fallback.read_text())
        except FileNotFoundError:
            return {}, False
        except (OSError, ValueError):
            return {}, True
        if not isinstance(registry, dict):
            return {}, True
        if registry.get('kind') == 'interactive' and registry.get('pid') == owner:
            return registry, False
    return {}, False


def _report_chrome(agent, styled_screen):
    return bool(prompt_actions.panel({'agent': agent}, styled_screen, ('', '', '', '1', '0', '0', '', '')))


def _live_status(entry, run, screen, login_screen=None, styled_screen=None, *, parse_screen=_parse_screen, read_only=False,
                 recover_history=True, screen_only=False):
    if styled_screen is None:  # callers that pass one frame may pass it styled
        styled_screen, screen = screen, prompt_actions.plain(screen)
    if not read_only and entry['agent'] == 'antigravity':
        capture_notices(entry, screen, parse_screen=parse_screen)
    elif not read_only:
        capture_quota_notices(entry, screen, parse_screen=parse_screen)
    if entry['agent'] == 'claude':
        import side_question
        # The /btw overlay covers the prompt area. Its answer is free text, so no other screen rule may read it.
        side = (side_question.detect(screen, styled_screen) if read_only
                else side_question.observe(entry, screen, styled_screen, parse_screen=parse_screen))
        if side:
            if read_only:
                side.update(answering=not side['done'], reason='side', requiresResponse=False)
            if not read_only:
                prompt_actions.ledger.forget(entry['id'])
            registry, unreadable = ({}, False) if screen_only else claude_registry_read(entry)
            # The overlay hides the status area. Without a registry status, the overlay's own answering state is the signal.
            working = registry['status'] == 'busy' if registry.get('status') else bool(side.get('answering'))
            status = {'state': 'Working' if working else 'Idle', 'approval': None, 'attention': side}
            if not side.get('answering'):
                mark_background_wait(status, entry, registry)
            mark_close_hold(status, entry, registry, unreadable, side=not screen_only)
            return status
    trust_card = trust_screen(entry, styled_screen)
    if trust_card and not verified_numbered_menu(entry, styled_screen, parse_screen=parse_screen):
        # A trust card Tether cannot read (another Codex version, a clipped card): show it, offer no answer.
        if not read_only:
            prompt_actions.ledger.forget(entry['id'])
        text = trust_unread(entry, sent=False) + '\n\n' + '\n'.join(screen.rstrip().splitlines()[-20:])
        # screenKeys []: the card refuses every raw key, so the page offers the terminal, not key buttons.
        return {'state': 'Approval', 'approval': {'id': None, 'text': text.strip(), 'actionable': False,
                                                  'screenKeys': []}}
    # No generic approval on a trust card: its Yes/No rows would answer Trust (B1170 review r2).
    pending = None if trust_card else parse_screen(
        {'claude': _claude_approval, 'antigravity': antigravity_approval}.get(entry['agent'], approval), screen)
    if pending:
        if not read_only:
            prompt_actions.ledger.forget(entry['id'])
        if entry['agent'] == 'antigravity':
            pending = agy_confirm_command(entry, pending)
        if (entry['agent'] == 'antigravity' and not pending['_agy_file'] and not pending['_agy_short']
                and not pending.get('_agy_mcp') and not pending.get('_agy_run')):
            pending = dict(pending, text=parse_screen(reflow_prompt, pending['text']))
        card = {k: v for k, v in pending.items() if not k.startswith('_')}
        if entry['agent'] == 'antigravity':
            # The server refuses every raw key on an agy approval card (require_antigravity_key_screen), so the page
            # offers the terminal, not key buttons (B1359 review r1 #5, B1391 r1 #3, B1415).
            card['screenKeys'] = []
        if entry['agent'] == 'antigravity' and card['actionable'] and pending['_agy_short'] and pending['_once'] is None:
            # No only (B1391): the card offers the No row and the terminal; the server refuses row 1.
            card['options'] = [option for option in card['options'] if option['id'] != pending['_numbers'][0]]
        unproven = pending.get('_agy_run') and card['actionable'] and pending['_once'] is None
        if unproven:
            # B1382: No only. The other rows run the command or change agy's standing permissions.
            card['options'] = [card['options'][pending['_reject']]]
            card['text'] += '\n\n' + AGY_COMMAND_NOT_WHOLE
        if (entry['agent'] == 'antigravity' and card['actionable'] and not unproven
                and (pending.get('_agy_mcp') or pending.get('_agy_denied'))):
            # Allow once and Deny only (B1360, B1541): the other rows change agy's standing permissions, and the server
            # refuses them.
            card['options'] = [option for at, option in enumerate(card['options'])
                               if at in (pending['_once'], pending['_reject'])]
            if pending.get('_agy_mcp') and pending['_once'] is None:
                card['text'] += '\n\n' + AGY_MCP_REFUSALS[pending['_agy_question']][1]
        return {'state': 'Approval', 'approval': card}
    center = None
    center_unread = None
    if entry['agent'] == 'codex':
        import codex_command_center
        center = codex_command_center.read(entry, styled_screen, parse_screen=parse_screen)
        center_unread = codex_command_center.unread(entry, styled_screen) if center is None else None
    in_center = center is not None or bool(center_unread)
    live = (claude_hooks.codex_live(entry, parse_screen=parse_screen)
            if entry['agent'] == 'codex' and not screen_only else None)
    if live is not None and live['waiting'] and not in_center:
        if parse_screen(codex_composer_ready, screen):
            # The composer replaces the approval card. A recorded abort or completion also ends the turn (B559).
            live = dict(live, waiting=False, busy=transcript_busy(entry.get('transcript')))
        else:
            if not read_only:
                prompt_actions.ledger.forget(entry['id'])
            detail = live.get('approval') or {}
            text = '\n\n'.join(part for part in ('Codex is waiting for your approval.', detail.get('tool'),
                              detail.get('text'), '\n'.join(screen.rstrip().splitlines()[-20:])) if part)
            # A trust card takes no raw key, so it gets no key buttons; an ordinary approval keeps them (review r3).
            return {'state': 'Approval', 'approval': {'id': None, 'text': text.strip(), 'actionable': False,
                                                      **({'screenKeys': []} if trust_card else {})}}
    registry, unreadable, spinner = {}, False, False
    idle_state = 'Idle'
    if entry['agent'] == 'claude':
        registry, unreadable = ({}, False) if screen_only else claude_registry_read(entry)
        spinner = parse_screen(claude_screen_working, screen) is True
        working = spinner or registry.get('status') == 'busy'
    elif live is not None:
        working = live['busy'] and not live['waiting']
    elif entry['agent'] == 'codex':
        working = not screen_only and transcript_busy(entry.get('transcript'))
    elif entry['agent'] == 'antigravity':
        report = current_report(entry)
        screen_working, has_composer = parse_screen(_antigravity_screen_activity, screen)
        busy = report.get('agent_state') in BUSY_STATES
        # agy can end a turn and leave "working" as its last status report (B1621): 21 of 56 chats on agy 1.6.3 did.
        # A working turn draws a spinner and "esc to cancel", so an old report loses to a screen that shows neither.
        if (busy and time.time() - report.get('reported_at', time.time()) > AGY_REPORT_SETTLE
                and parse_screen(antigravity_stop_state, screen) is False):
            busy = False
        working = busy or screen_working is True
        if screen_working is None and has_composer:
            idle_state = 'Unknown'
        if report.get('tool_confirmation_pending'):
            text = ('Antigravity waits for tool confirmation. Check the terminal view.'
                    if entry.get('agy_credential') == antigravity_provider.VERTEX else screen.strip())
            return {'state': 'Approval', 'approval': {'id': None, 'text': text, 'actionable': False}}
    else:
        working = False
    info = None
    # Check chrome before any extra tmux call. The action route brackets its
    # single fresh styled capture with metadata reads under SEND_LOCK.
    if not in_center and parse_screen(_report_chrome, entry['agent'], styled_screen):
        if screen_only:
            info = prompt_actions.panel(entry, styled_screen, ('', '', '', '1', '0', '0', '', ''))
        else:
            metadata = prompt_actions.metadata(entry, run)
            info = prompt_actions.panel(entry, styled_screen, metadata) if read_only else (
                prompt_actions.ledger.observe(entry, styled_screen, metadata))
    elif not read_only:
        prompt_actions.ledger.forget(entry['id'])
    dialog = None
    if entry['agent'] == 'claude' and not info:
        import claude_dialog
        dialog = (claude_dialog.read(entry, styled_screen, run, parse_screen=parse_screen) if recover_history
                  else claude_dialog.parse(styled_screen))
    needed = info or attention(entry, screen, working, login_screen=login_screen, styled_screen=styled_screen,
                               dialog=dialog, center=center, center_unread=center_unread, parse_screen=parse_screen,
                               read_only=read_only, screen_only=screen_only)
    state = 'Working' if working else idle_state
    if needed and needed.get('requiresResponse') is False:  # navigation does not ask for an answer
        status = {'state': state, 'approval': None, 'attention': needed}
        if entry['agent'] == 'claude':
            if not spinner:
                mark_background_wait(status, entry, registry)
            mark_close_hold(status, entry, registry, unreadable)
        return status
    if needed:
        status = {'state': 'Input needed', 'approval': None, 'attention': needed}
        if entry['agent'] == 'claude':
            mark_close_hold(status, entry, registry, unreadable)
        return status
    if waiting_approval(registry) and (_attention_seen.get(entry['id']) or {}).get('reason') != 'menu':
        # The screen parser missed this prompt. Show it read-only: the option keys are not known.
        reason = {'permission prompt': 'Claude is waiting for your permission.', 'sandbox request': 'Claude is waiting for sandbox access.',
                  'worker request': 'A worker agent is waiting for your permission.'}.get(registry['waitingFor'], registry['waitingFor'])
        text = reason + '\n\n' + '\n'.join(screen.rstrip().splitlines()[-20:])
        status = {'state': 'Approval', 'approval': {'id': None, 'text': text.strip(), 'actionable': False}}
        if entry['agent'] == 'claude':
            mark_close_hold(status, entry, registry, unreadable)
        return status
    status = {'state': state, 'approval': None}
    if (not read_only and entry['agent'] == 'claude' and not working
            and (reply := suggestion(entry, run, parse_screen=parse_screen))):
        status['suggestion'] = reply
    if entry['agent'] == 'claude':
        if not spinner:
            mark_background_wait(status, entry, registry)
        mark_close_hold(status, entry, registry, unreadable)
    return status


def mark_background_wait(status, entry, registry):
    """Add backgroundWait to a Working Claude status when the turn ended and only a background agent runs (B1368).

    Claude Code keeps its registry at "busy" for that whole wait, so the state stays Working: every writer, close,
    sleep, restart and tidy path keeps main's rule. The flag is for display only. The UI shows the word Idle with the
    agent chip, and the end-of-turn notification counts the turn as done. The caller adds it only with no spinner on
    screen and no /btw answer in progress; claude_hooks.claude_busy holds the rest of the proof."""
    if status['state'] == 'Working' and registry.get('status') == 'busy' and not claude_hooks.claude_busy(entry, registry):
        status['backgroundWait'] = True
    return status


def mark_close_hold(status, entry, registry, unreadable, *, side=False):
    """Mark a Claude status that close sweeps and guarded closes must not end (B1372).

    Display state stays Idle for background shells and monitors (registry status 'shell' or 'monitor'), so the tab
    list still shows Idle with its task chip while every sweep and guarded close refuses. An unreadable registry, or
    a /btw overlay covering the screen with no readable registry status for a tracked thread, fails closed."""
    if entry.get('agent') != 'claude':
        return status
    if unreadable:
        status['closeHold'] = 'unreadable'
    elif registry.get('status') in CLAUDE_BACKGROUND_STATUSES:
        status['closeHold'] = 'background'
    elif side and not registry.get('status') and entry.get('thread'):
        status['closeHold'] = 'unreadable'
    return status


class ConversationChanged(RuntimeError):
    pass


def verify(entry, run=subprocess.run, *, leave_copy_mode=False, identity_only=False, untitled=False, trust_card=False):
    """Check that the pane still runs the tab's agent and conversation before a write. For Codex it also refuses
    while the pane may show a folder trust card (refuse_trust_screen), unless the caller is menu_choose
    (trust_card=True), which verifies the card itself."""
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        import agy_acp
        try:
            agy_acp.verify(entry, run=run)
        except agy_acp.HostStale as exc:
            raise ConversationChanged(str(exc)) from exc
        return
    if not identity_only and not detection_rules.available(entry['agent']):
        raise RuntimeError('Tether could not load its prompt rules for this agent. Check the server log.')
    pid = entry['owner_pid']
    proc = Path(procinfo.ROOT)
    valid_comm = {'claude': ('claude',), 'codex': ('codex',), 'antigravity': ('agy', 'exe')}[entry['agent']]
    try:
        process_comm = procinfo.comm(pid, proc)
        started = process_start(pid)
    except (FileNotFoundError, ProcessLookupError):
        raise ConversationChanged('The agent restarted. Reload its tab before sending.') from None
    if started != entry['process_start'] or process_comm not in valid_comm:
        raise ConversationChanged('The agent restarted. Reload its tab before sending.')
    template = '#{pane_pid}\t#{pane_current_command}\t#{pane_in_mode}'
    if leave_copy_mode:
        template += '\t#{pane_mode}'
    result = run([paths.TMUX, 'display-message', '-p', '-t', entry['id'], template],
                 check=True, capture_output=True, text=True, timeout=5)
    root, command, in_mode, *modes = result.stdout.strip().split('\t')
    scrollback = leave_copy_mode and in_mode == '1' and modes in (['copy-mode'], ['view-mode'])
    valid_command = command in {'claude': ('claude',), 'codex': ('node', 'codex'), 'antigravity': ('agy', 'exe')}[entry['agent']]
    if procinfo.DARWIN and entry['agent'] == 'claude' and re.fullmatch(r'\d+\.\d+\.\d+', command):
        valid_command = True
    if not identity_only and ((in_mode != '0' and not scrollback) or not valid_command):
        raise RuntimeError('Return to the agent prompt in Termius before sending.')
    ancestor = pid
    try:
        while ancestor != int(root) and ancestor > 1:
            ancestor = procinfo.parent(ancestor, proc)
    except (FileNotFoundError, ProcessLookupError):
        raise ConversationChanged('The agent no longer belongs to this tmux pane.') from None
    if ancestor != int(root):
        raise ConversationChanged('The agent no longer belongs to this tmux pane.')
    if entry['agent'] == 'claude':
        pending = entry.get('pending_conversation')
        path = paths.HOME / '.claude/sessions' / f'{pid}.json' if pending else Path(entry['registry'])
        try:
            registry = json.loads(path.read_text())
        except FileNotFoundError:
            if not pending:
                raise ConversationChanged('The Claude conversation changed. Reload its tab.') from None
        except ValueError:
            raise RuntimeError('Tether could not read the Claude conversation. Try again.') from None
        else:
            if pending:
                # Discovery binds only an interactive registry of this process (agents.claude_registries).
                if isinstance(registry, dict) and registry.get('kind') == 'interactive' and registry.get('pid') == pid:
                    raise ConversationChanged('The Claude conversation changed. Reload its tab.')
            elif not isinstance(registry, dict) or registry.get('sessionId') != entry['thread'] or registry.get('pid') != pid:
                raise ConversationChanged('The Claude conversation changed. Reload its tab.')
    elif entry['agent'] == 'antigravity':
        if not entry.get('pending_conversation'):
            lock = Path(entry.get('agy_root') or AGY_ROOT) / 'presence' / (entry['thread'] + '.lock')
            if lock.exists():
                if not any(target == lock for target in procinfo.resolved_fds(pid, proc)):
                    raise ConversationChanged('The Antigravity conversation changed. Reload its tab.')
            else:
                cache_file = AGY_CACHE / (entry['thread'] + '.json')
                if cache_file.is_file():
                    try:
                        cached = json.loads(cache_file.read_text())
                        if cached.get('conversation_id') != entry['thread']:
                            raise ConversationChanged('The Antigravity conversation changed. Reload its tab.')
                    except (OSError, ValueError):
                        pass
    elif entry['agent'] == 'codex':
        verify_codex(entry, run, untitled=untitled)
    if scrollback:
        leave_scrollback(entry, run, mode='\t'.join((in_mode, modes[0])))
    if entry['agent'] == 'codex' and not identity_only and not trust_card:
        refuse_trust_screen(entry, run)


class CodexTitleUnread(RuntimeError):
    def __init__(self):
        super().__init__('Tether could not read the Codex tab title. Try again. A custom tui.terminal_title must '
                         'show "thread-name" and "project-name", or "thread-id".')


class CodexUnresolved(RuntimeError):
    def __init__(self):
        super().__init__('Tether cannot tell which Codex conversation this tab shows. '
                         'Give it a unique name with /rename in Codex, then reload its tab.')


def verify_codex(entry, run, *, untitled=False):
    """An open rollout binds the process directly. Daemon clients need discovery's live title check. untitled: the
    caller shows a screen that Codex draws before any session; a pane with no session yet then needs no title, and
    threads only of folders it does not name are other clients' (agents.foreign_candidates_only)."""
    from agents import codex_database, codex_recheck, foreign_candidates_only, open_rollout

    def held_rollout():
        db = codex_database()
        try:
            return open_rollout(db, entry['owner_pid'])
        finally:
            db.close()

    if entry.get('codex_binding') == 'open' and (held := held_rollout()):
        if entry.get('pending_conversation') or held[0] != entry['thread']:
            raise ConversationChanged('The Codex conversation changed. Reload its tab.')
        return
    try:
        fresh = codex_recheck(entry, run)
    except (OSError, subprocess.SubprocessError, ValueError):
        # Without the process table only an in-process rollout still proves the conversation.
        held = held_rollout()
        if held and not entry.get('pending_conversation') and held[0] == entry['thread']:
            return
        raise RuntimeError('Tether could not check the Codex conversation. Try again.') from None
    pre_session = bool(untitled and fresh and fresh.get('pending_conversation') and entry.get('pending_conversation')
                       and fresh['thread'] == entry['thread']
                       and (not fresh.get('codex_unresolved') or foreign_candidates_only(fresh, run)))
    if fresh and fresh.get('codex_binding') != 'open' and not fresh.get('codex_title_read') and not pre_session:
        # The title is the only word from a daemon client itself; startup arguments and folder guesses go stale.
        raise CodexTitleUnread()
    if not fresh or fresh['thread'] != entry['thread'] or bool(fresh.get('pending_conversation')) != bool(entry.get('pending_conversation')):
        raise ConversationChanged('The Codex conversation changed. Reload its tab.')
    if fresh.get('codex_unresolved') and not pre_session:
        raise CodexUnresolved()
    if not fresh.get('pending_conversation') and fresh.get('codex_binding') not in ('open', 'title'):
        # A startup argument or a folder/time guess is good enough to show a chat, never to type into one: the pane
        # may show another conversation of the same folder. Codex names a thread after its first reply.
        raise RuntimeError('Tether cannot confirm which Codex conversation this tab shows. Wait for Codex to name it, '
                           'or name it with /rename in Codex, then reload its tab.')


class DraftError(RuntimeError):
    """The agent input box holds text, so sending would mix it with the new message."""


class DraftUnverified(RuntimeError):
    STALE_POINTER = ('Tether pasted the message, but the draft did not show exactly that text, so Tether did not send '
                     'it and removed the file that the pasted text names. Clear the draft in the tab and send again.')

    # Enter would answer the question, so this text must not say to press it (B1407).
    QUESTION = ('Claude opened a question or a menu while Tether pasted the message, so Tether did not press Enter. '
                'Answer it or close it first. Then check the draft in the tab: send it there, or send the message again '
                'if the draft is empty.')

    # Enter would send the path without the picture, so this text must not say to press it (B1684).
    PLAIN_PICTURE = ('Codex kept a picture as a plain file path and did not attach it, so Tether did not press Enter. '
                     'Clear the draft in the tab and send again.')

    def __init__(self, *, too_long=False, typed=False, stale_pointer=False, question=False, unchecked=None,
                 pasted=True, plain_picture=False):
        """unchecked: the Codex version when CODEX_EXACT_WRAP_VERSIONS lacks it ('' when Tether cannot read it).
        pasted=False: Tether refused before the paste, so the box is still empty."""
        self.unchecked = unchecked
        self.pasted = pasted
        self.plain = pasted and not (too_long or typed or stale_pointer or question or plain_picture)
        name = f'Codex {unchecked}' if unchecked else 'this Codex version'
        if not pasted:
            super().__init__(f'Tether did not paste this message, because it has not checked how {name} draws a message '
                             'like this one. Send one that fits on one row, or type it in the terminal.')
            return
        note = '' if unchecked is None else f' Tether has not checked how {name} draws a long message.'
        super().__init__((self.STALE_POINTER if stale_pointer else
                         self.QUESTION if question else
                         self.PLAIN_PICTURE if plain_picture else
                         'This message is too long for Tether to verify in the tab. Send a shorter message.'
                         if too_long else
                         'Someone typed in this terminal while Tether pasted the message, so it did not press Enter. '
                         'Review the draft in the tab and press Enter to send.'
                         if typed else
                         'Tether pasted the message but could not verify the full draft, so it did not press Enter. '
                         'Review it in the tab and press Enter to send.') + note)


class UnconfirmedDelivery(RuntimeError):
    """The message may have been submitted. Sending it again may duplicate it."""

    delivery = 'unknown'  # command_router keeps the op_id of such a send, so a replay does not send again (B1658)


class DeliveryUncertain(UnconfirmedDelivery):
    ENTER_MESSAGE = ('Tether pressed Enter but could not read the tab afterward, so delivery is unconfirmed. '
                     'Check the tab before you retry.')
    STARTUP_MESSAGE = ('Codex is still starting. It holds your message and sends it when startup ends, '
                       'so do not send it again. If no answer comes, check the tab.')
    QUEUED_MESSAGE = ('Codex shows the start of your message in its queue and sends it when it is ready, '
                      'so do not send it again. If no answer comes, check the tab.')
    HANDOFF_MESSAGE = ('Tether sent the message but could not save its handoff state. '
                       'Check the tab before you retry.')
    HOST_MESSAGE = ('Tether sent the message to Antigravity but lost the answer, so delivery is unconfirmed. '
                    'Check the tab before you retry.')

    def __init__(self, message=None):
        super().__init__(message or self.ENTER_MESSAGE)


DRAFT_QUIET = 10
_quiet_drafts = {}


def stash_quiet_draft(entry, run=subprocess.run, now=time.monotonic):
    """Stash only Claude drafts that have stayed unchanged for ten seconds."""
    if entry.get('agent') != 'claude':
        return None
    pane = entry['id']
    try:
        text = '\n'.join(prompt_draft(entry, run))
        if not text.strip():
            _quiet_drafts.pop(pane, None)
            return None
        first_text, first_seen = _quiet_drafts.get(pane, (None, None))
        seen = now()
        if text != first_text:
            _quiet_drafts[pane] = (text, seen)
            raise DraftError('There is an unsent draft. Wait for it to stay unchanged before review delivery.')
        if seen - first_seen < DRAFT_QUIET:
            raise DraftError('There is an unsent draft. Wait for it to stay unchanged before review delivery.')
        verify(entry, run)
        run([paths.TMUX, 'send-keys', '-t', pane, 'C-s'],
            check=True, capture_output=True, timeout=5)
        for attempt in range(11):
            if not any(prompt_draft(entry, run)):
                _quiet_drafts.pop(pane, None)
                return text
            if attempt < 10:
                time.sleep(.1)
        raise DraftError('Could not stash the unsent draft.')
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError('Could not stash the unsent draft.') from exc


def restore_check(entry, stashed, run=subprocess.run, sleep=time.sleep):
    """Claude restores its stash on submit; toggle it only if the box stays empty."""
    try:
        for attempt in range(21):
            text = ''.join(''.join(prompt_draft(entry, run)).split())
            if text:
                return
            if attempt < 20:
                sleep(.1)
        verify(entry, run)
        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'C-s'],
            check=True, capture_output=True, timeout=5)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        # Delivery already succeeded. A failed check must not cause a duplicate send.
        return


UNSENT_KEPT = ('There is text in the Antigravity input box after the failed send. It may be Tether\'s message. '
               'Check it in the terminal before you send again.')
UNSENT_UNCHECKED = ('Tether could not check the Antigravity input box after the failed send. '
                    'Open the terminal: its text may still be there.')


def with_unsent_note(text, exc):
    """Add the note that submit puts on an Antigravity failure after its paste (B1038), when the text lacks it."""
    note = getattr(exc, 'unsent_note', '')
    return f'{text} {note}' if note and note not in text else text


def clear_unsent(entry, message, run=subprocess.run):
    """Remove a failed send only if the complete draft still matches it."""
    if entry['agent'] == 'antigravity':
        return  # No key: Tether cannot prove the text in the box is its own paste; submit reports it (B1038).
    try:
        draft = prompt_draft(entry, run, verified_box=True)
        if getattr(draft, 'complete', True) and _pending_draft(draft, message):
            clear_draft(entry, run, expect=draft)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError('Could not clear the unsent message.') from exc


class PaneTooSmall(RuntimeError):
    """The pane cannot show enough of the input or control to act safely."""


# A visible, readable input always wins. Diagnose pane size only when the input is missing.
MIN_INPUT_ROWS = 8
MIN_INPUT_COLS = 40
SIZE_HELP = 'This pane is too small to read safely. Zoom it in Terminals, or make it at least 40 columns by 8 rows, then try again.'


def small_pane_reason(entry, run=subprocess.run):
    """Explain a hidden input box using read-only tmux queries; None if size is not the cause or queries fail."""
    try:
        result = run([paths.TMUX, 'display-message', '-p', '-t', entry['id'],
                      '#{pane_width}\t#{pane_height}\t#{window_width}\t#{window_height}\t'
                      '#{session_name}\t#{window_name}\t#{window-size}'],
                     check=True, capture_output=True, text=True, timeout=5)
        if result.returncode:
            return None
        pw, ph, ww, wh, session, window, sizing = result.stdout.rstrip('\n').split('\t')
        pw, ph, ww, wh = map(int, (pw, ph, ww, wh))
        if min(pw, ph, ww, wh) <= 0 or not session or not sizing or (ph >= MIN_INPUT_ROWS and pw >= MIN_INPUT_COLS):
            return None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return SIZE_HELP


# Codex 0.170's footer under its input (fixtures codex_0.170.0_restart/): an optional status block that starts with the
# model ("GPT-6.2-Sol max · ~/project ·") and wraps anywhere (a long folder path fills whole rows), then one hint row
# ("← for agents · ? for shortcuts", with an optional "⚠ 4 warnings · f2 to view"). Every row must fit: a phrase
# somewhere in the rows is not enough (R8). Codex indents every footer row by exactly two spaces, wrapped rows too.
CODEX_STATUS_START = re.compile(r'^(?:' + codex_efforts.MODEL_NAME + r'|[A-Za-z][\w.-]*\d[\w.-]*)'
                                r'(?:\s+(?:default|' + codex_efforts.PATTERN + r'))?'
                                r'(?:\s+(?:fast|ultrafast))?\s+·(?:\s|$)', re.I)
CODEX_FOOTER_INDENT = re.compile(r'^  \S')
# One space can be all that separates the hint from the warnings: in 40 columns "← for agents ⚠ 1 warning · f2 to view"
# fills the row (rust-v0.177.3 passive_hints.rs, Row::width; fixtures codex_*_one_space/; B1679).
CODEX_HINT = r'(?:\?\s+for\s+shortcuts|←\s+for\s+agents)'
CODEX_HINT_ROW = re.compile(rf'^{CODEX_HINT}(?:\s+·\s+{CODEX_HINT})*'
                            r'(?:\s+⚠\s+\d+\s+(?:warnings?\s+·\s+f2\s+to\s+view|·\s+f2))?$')


def codex_input_box(lines, start, end, *, slash_menu=False, width=None):
    """True when the Codex input ends at a blank line and only Codex's own footer follows: an optional status block
    that starts with the model row or the Ultra banner, and the hint row last. The slash menu can hide the hint.
    Codex 0.177.3 can draw the blank padding rows above and below the input as rules (codex_frame_state); width is
    the measured pane width those rules must span."""
    if codex_frame_state(lines, start, width) is None:
        return False
    lines = codex_unframed(lines, start, width)
    if end >= len(lines):
        return slash_menu
    if lines[end].strip():
        return False
    rows = [line.rstrip() for line in lines[end + 1:] if line.strip()]
    if lines[start].startswith('»') and rows and rows[0].strip() == 'U L T R A':
        rows = rows[1:]
    if rows:
        rows[-1] = codex_without_context(rows[-1])
    if slash_menu and rows and (not rows[-1] or CODEX_PLAN_BARE.match(rows[-1])):
        rows = rows[:-1]
    if not all(CODEX_FOOTER_INDENT.match(row) for row in rows):
        return False
    rest = [row.strip() for row in rows]
    if len(rest) > 6:
        return False
    if rest and CODEX_HINT_ROW.fullmatch(rest[-1]):
        rest.pop()
    elif not slash_menu:
        return False
    return not rest or (CODEX_STATUS_START.match(rest[0]) is not None
                        and not any(NUMBERED_ITEM.match(row) for row in rest[1:]))


AGY_CHECKED_VERSION = '1.6.7'  # Stop, the composer and the model picker
AGY_SCREEN_CHANGED = (f' An Antigravity update may have changed the screen. '
                      f'Tether recognizes Antigravity CLI {AGY_CHECKED_VERSION}.')
AGY_UNVERIFIED_BOX = ('Cannot verify the Antigravity input box on screen. '
                      'Open the pane in Terminals to see what it shows.' + AGY_SCREEN_CHANGED)


def agy_screen_changed(entry=None):
    version = _agent_version(entry) if entry else None
    if version:
        if version == AGY_CHECKED_VERSION:
            return f' Tether does not recognize this Antigravity CLI {version} screen.'
        return (f' Antigravity CLI {version} may have changed the screen. '
                f'Tether recognizes Antigravity CLI {AGY_CHECKED_VERSION}.')
    return AGY_SCREEN_CHANGED


def agy_unverified_box(entry=None):
    return ('Cannot verify the Antigravity input box on screen. '
            'Open the pane in Terminals to see what it shows.' + agy_screen_changed(entry))


AGY_WORKING = 'Antigravity is working. Send the command when it finishes.'
AGY_BUSY_HINT = 'esc to cancel'
# The screen can turn idle shortly before agy reports it, and busy shortly after (B1621: 0.5 s live on 1.6.4).
AGY_REPORT_SETTLE = 15
AGY_QUEUE_HINT = ' (alt+m to send immediately)'
AGY_QUEUE_HINT_WIDTH = 40
AGY_STATUS_ROW = detection_rules.pattern('antigravity', 'AGY_STATUS_ROW')
AGY_STATUS_TIP = detection_rules.pattern('antigravity', 'AGY_STATUS_TIP')
AGY_QUEUED_LAST = detection_rules.pattern('antigravity', 'AGY_QUEUED_LAST')
AGY_TASK_ROW = detection_rules.pattern('antigravity', 'AGY_TASK_ROW')
AGY_TASK_MORE = detection_rules.pattern('antigravity', 'AGY_TASK_MORE')
AGY_FOOTER = detection_rules.pattern('antigravity', 'AGY_FOOTER')
AGY_PANEL_HEADER = detection_rules.pattern('antigravity', 'AGY_PANEL_HEADER')
AGY_PANEL_FOOTER = detection_rules.pattern('antigravity', 'AGY_PANEL_FOOTER')
AGY_PANEL_MODEL_STATUS = detection_rules.pattern('antigravity', 'AGY_PANEL_MODEL_STATUS')
AGY_PANEL_KEYS = {
    'help': ('Up', 'Down', 'Left', 'Right', 'Tab', 'Escape'),
    'usage': ('Up', 'Down', 'Escape'),
}
AGY_COMMAND_VERSION = '1.5.28'
AGY_REFUSED_COMMANDS = {
    'keybindings': (f'Tether cannot run /keybindings on Antigravity CLI {AGY_COMMAND_VERSION} because it opens '
                    'an interactive terminal editor ($EDITOR) that Tether cannot drive safely. Run /keybindings '
                    'in the terminal view.'),
    'open': (f'Tether cannot run /open on Antigravity CLI {AGY_COMMAND_VERSION} because it opens a file in the '
             'terminal editor ($EDITOR) that Tether cannot drive safely. Use Tether’s file viewer or open the '
             'terminal view.'),
    'record': (f'Tether cannot run /record on Antigravity CLI {AGY_COMMAND_VERSION} because it records from the '
               'server’s local microphone, not your device. Use the microphone button in Tether’s message box instead.'),
    'voice': (f'Tether cannot run /voice on Antigravity CLI {AGY_COMMAND_VERSION} because it uses the server’s '
              'local microphone and speaker, not your device. Use the microphone button in Tether’s message box instead.'),
}


def _agy_hint_re(pattern):
    """A panel's key hints in both exact spellings (agy_hints). The pattern may hold no escape that changes meaning in
    lower case, such as \\S."""
    return re.compile('|'.join(f'(?:{spelling})' for spelling in agy_hints(pattern)))


# Verified Antigravity CLI 1.5.28 composer-anchored panels and pickers (server/fixtures/antigravity_1.5.28_commands).
# (name, title, header_re, footer_re, keys, require_status)
_AGY_EXTRA_PANELS = (
    ('context', 'Context Usage', re.compile(r'└ Context Usage'),
     _agy_hint_re(r'↑/↓ Scroll · pgup/pgdown Page · ctrl\+end Bottom(?: · |\n)ctrl\+home Top · esc Close'),
     ('Up', 'Down', 'Escape'), False),
    ('credits', 'AI Credits', re.compile(r'Antigravity CLI credits'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate enter Select / Toggle esc Close'),
     ('Up', 'Down', 'Enter', 'Escape'), True),
    ('agents', 'Agents', re.compile(r'Create New Agents'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate enter Select / Toggle k Kill Active Subagent esc Go Back'),
     ('Up', 'Down', 'Enter', 'Escape'), True),
    ('artifact', 'Artifacts', re.compile(r'Artifacts'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate p preview enter open ctrl\+g open in editor esc Dismiss'),
     ('Up', 'Down', 'Enter', 'Escape'), True),
    ('tasks', 'Tasks', re.compile(r'Tasks'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate ←/→ Page enter View output k Kill Task x Remove Task From List'),
     ('Up', 'Down', 'Left', 'Right', 'Enter'), True),
    ('skills', 'Skills', re.compile(r'Skills'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate enter View esc Cancel'),
     ('Up', 'Down', 'Enter', 'Escape'), True),
    ('hooks', 'Hooks', re.compile(r'Hooks'),
     _agy_hint_re(r'↑/↓ Navigate · enter Select'),
     ('Up', 'Down', 'Enter'), True),
    ('permissions', 'Permissions', re.compile(r'Permission Config Editor'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate enter Save esc Close'),
     ('Up', 'Down', 'Enter', 'Escape'), True),
    ('config', 'Settings', re.compile(r'Settings'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate ←/→ Change enter Select esc Clear Search/Exit'),
     ('Up', 'Down', 'Left', 'Right', 'Enter', 'Escape'), True),
    ('mcp', 'MCP Servers', re.compile(r'MCP Servers'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate enter Actions esc Exit'),
     ('Up', 'Down', 'Enter', 'Escape'), True),
    ('projects', 'Projects', re.compile(r'Projects'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate enter (?:New Project|Select) esc Close'),
     ('Up', 'Down', 'Enter', 'Escape'), False),
    ('feedback', 'Submit Feedback', re.compile(r'Submit Feedback'),
     _agy_hint_re(r'esc Cancel · 1-6 Select & Continue · enter Continue'),
     ('Up', 'Down', '1', '2', '3', '4', '5', '6', 'Enter', 'Escape'), True),
    ('theme', 'Color Scheme', re.compile(r'Color Scheme'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate enter Save esc Cancel'),
     ('Up', 'Down', 'Enter', 'Escape'), True),
    ('effort', 'Set Effort', re.compile(r'Set Effort'),
     _agy_hint_re(r'Keyboard: ←/→ Effort enter Select esc Go Back'),
     ('Left', 'Right', 'Enter', 'Escape'), True),
    ('resume', 'Conversations', re.compile(r'CLI Other \(tab to cycle\)'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate ←/→ Page ctrl\+f Grouped View enter Select f2 Rename f4 Delete tab Switch Tab esc Go back / Clear search'),
     ('Up', 'Down', 'Left', 'Right', 'Tab', 'Enter', 'Escape'), True),
    ('rewind', 'Rewind Conversation', re.compile(r'Rewind Conversation'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate enter Select esc Cancel'),
     ('Up', 'Down', 'Enter', 'Escape'), True),
    ('plugin', 'Plugins', re.compile(r'Plugins'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate ←/→ Page tab Cycle Tabs enter Expand Details space Toggle Enable esc Exit'),
     ('Up', 'Down', 'Left', 'Right', 'Tab', 'Space', 'Enter', 'Escape'), True),
    ('model', 'Switch Model', re.compile(r'Switch Model'),
     _agy_hint_re(r'Keyboard: ↑/↓ Navigate(?: ←/→ Effort)?(?: enter Select)? esc Go Back'),
     ('Up', 'Down', 'Left', 'Right', 'Enter', 'Escape'), True),
)
_AGY_PANEL_TITLES = {'help': 'Help', 'usage': 'Models & Quota'}
_AGY_CHANGELOG_COUNT = re.compile(r'\(\d+–\d+ of \d+ lines\)')
_AGY_DIFF_FOOTER = re.compile(r'←/→ switch view · ↑/↓/j/k navigate · enter view diff · / search · esc dismiss')


def _is_antigravity_panel_header(normalized):
    return bool(AGY_PANEL_HEADER.fullmatch(normalized)
                or any(spec[2].fullmatch(normalized) for spec in _AGY_EXTRA_PANELS))


AGY_QUEUE_FOOTERS = ('  Press up to edit queued messages', '  press ↑ to edit queued messages')  # to 1.6.6; 1.6.7
# B911: the same footer as AGY_FOOTER (agy 1.5.25), with the hint captured as its own field.
AGY_STOP_FOOTER = re.compile(r'(\? for shortcuts|' + re.escape(AGY_BUSY_HINT) + '|'
                             + '|'.join(map(re.escape, AGY_QUEUE_FOOTERS)) + r')?(?: {2,}\S.*)?')


def _antigravity_composer(rows):
    """Locate the composer and optional task block and footer in plain, right-trimmed rows."""
    index = len(rows) - 1
    while index >= 0 and not rows[index]:
        index -= 1
    footer = ''
    if index >= 0 and not re.fullmatch(r'─{3,}', rows[index]):
        footer = rows[index]
        if len(footer) - len(footer.lstrip()) < 2 and index and len(footer) == len(rows[index - 1]) \
                and _antigravity_known_status(footer.strip()):
            footer = '  ' + footer.strip()  # With a draft, agy 1.6.3 lets the status fill the whole width (B1561).
        if not AGY_FOOTER.fullmatch(footer):
            return None
        index -= 1
    if index < 0 or not re.fullmatch(r'─{3,}', rows[index]):
        return None
    rule = rows[index]
    index -= 1
    task_index = index
    if task_index >= 0 and AGY_TASK_MORE.fullmatch(rows[task_index]):
        task_index -= 1
    if task_index >= 0 and AGY_TASK_ROW.match(rows[task_index]):
        while task_index >= 0 and AGY_TASK_ROW.match(rows[task_index]):
            task_index -= 1
        if task_index < 0 or rows[task_index] != rule:
            return None
        index = task_index - 1
    elif task_index != index:
        return None  # An orphan "  ↓ N more" row without task rows above it is unverified.
    end = index + 1
    while index >= 0 and (not rows[index] or rows[index].startswith('  ')):
        index -= 1
    if index < 1 or not re.match(r'^>(?: |$)', rows[index]) or rows[index - 1] != rule:
        return None
    return index, end, footer


def antigravity_panel_view(rows):
    """Verify a captured Antigravity 1.5.25/1.5.28 panel or picker layout in plain, right-trimmed rows."""
    last = len(rows) - 1
    while last >= 0 and not rows[last]:
        last -= 1
    if last < 0:
        return None
    has_status = AGY_PANEL_MODEL_STATUS.fullmatch(rows[last]) is not None
    content_end = last if has_status else last + 1

    # Full-screen panels (/changelog, /diff) have no composer box above them.
    first = next((i for i in range(content_end) if rows[i]), None)
    if first is not None:
        head = ' '.join(rows[first].split())
        tail_rows = [' '.join(row.split()) for row in rows[first + 1:content_end] if row]
        if (head == 'Antigravity CLI Changelog' and has_status and len(tail_rows) >= 2
                and _AGY_CHANGELOG_COUNT.fullmatch(tail_rows[-2]) and tail_rows[-1] in agy_hints('↑/↓ Navigate · esc Cancel')):
            return {'name': 'changelog', 'title': 'Changelog', 'keys': ('Up', 'Down', 'Escape'),
                    'lines': rows[first:content_end]}
        if (head == 'Diff (git) All Changes Per Turn Commit Tree' and tail_rows
                and _AGY_DIFF_FOOTER.fullmatch(tail_rows[-1])):
            return {'name': 'diff', 'title': 'Diff', 'keys': ('Up', 'Down', 'Left', 'Right', 'Enter', 'Escape'),
                    'lines': rows[first:content_end]}

    for index in range(3, content_end):
        normalized = ' '.join(rows[index].split())
        header = AGY_PANEL_HEADER.fullmatch(normalized)
        spec = None
        if header is None:
            spec = next((item for item in _AGY_EXTRA_PANELS if item[2].fullmatch(normalized)), None)
            if spec is None:
                continue
        require_status = True if header is not None else spec[5]
        if require_status and not has_status:
            continue
        # When present, the right-aligned status ends in the same column as the composer rules.
        if has_status and len(rows[index - 1]) != len(rows[last]):
            continue
        if not (box := _antigravity_composer(rows[:index])) or box[1] != index - 1:
            continue
        tail = [' '.join(row.split()) for row in rows[index + 1:content_end] if row][-3:]
        if header is not None:
            name = header.lastgroup
            for start in range(len(tail)):
                # The narrow usage footer drops a separator at the physical row break.
                for separator in (' ', '\n'):
                    footer = AGY_PANEL_FOOTER.fullmatch(separator.join(tail[start:]))
                    if footer and footer.lastgroup == name:
                        return {'name': name, 'title': _AGY_PANEL_TITLES[name], 'keys': AGY_PANEL_KEYS[name],
                                'lines': rows[index:content_end]}
        else:
            name, title, _, footer_re, keys, _ = spec
            for start in range(len(tail)):
                for separator in (' ', '\n'):
                    if footer_re.fullmatch(separator.join(tail[start:])):
                        return {'name': name, 'title': title, 'keys': keys,
                                'lines': rows[index:content_end]}
    return None


def antigravity_panel(rows):
    """Verify a captured Antigravity panel layout in plain, right-trimmed rows."""
    view = antigravity_panel_view(rows)
    return {'name': view['name'], 'keys': view['keys']} if view is not None else None


def _antigravity_queue_rows(rows, start):
    end = start - 1  # The rule directly above the composer.
    index = end
    while index > 0 and rows[index - 1].startswith('▸ '):
        index -= 1
    return rows[index:end]


def _antigravity_has_queue_row(rows, start):
    if start < 2:
        return False
    if AGY_QUEUED_LAST.fullmatch(rows[start - 2]):
        return True
    # Below 40 columns agy 1.6.3 leaves the send hint out (B1226), and a bare ▸ row can be a collapsed thought. The
    # footer then has to show the queue.
    footer = next((row for row in reversed(rows) if row), '')
    return (len(rows[start - 1]) < AGY_QUEUE_HINT_WIDTH and rows[start - 2].startswith('▸ ')
            and _antigravity_footer_hint(footer) in AGY_QUEUE_FOOTERS)


def _antigravity_footer_hint(footer):
    # AGY_FOOTER can also read a changed hint as right-column text.
    hint = AGY_STOP_FOOTER.fullmatch(footer)
    return hint[1] if hint else None


# Verified agy 1.5.29 update_steps checklist (fixtures/antigravity_1.5.29_tasks):
# "  ⎿  ✓ ...", "     ● ...", optional "     ⋮ N more".
_AGY_STEP_HEAD = re.compile(r'^  ⎿  [✓●○–✗] \S')
_AGY_STEP_ITEM = re.compile(r'^     [✓●○–✗] \S')
_AGY_STEP_MORE = re.compile(r'^     ⋮ [1-9]\d* more$')


def _antigravity_steps_top(rows, index):
    """If rows[:index + 1] ends with a verified update_steps checklist, return the row index above its header."""
    cursor = index
    if cursor >= 0 and _AGY_STEP_MORE.fullmatch(rows[cursor]):
        cursor -= 1
    while cursor >= 0 and _AGY_STEP_ITEM.match(rows[cursor]):
        cursor -= 1
    if cursor >= 0 and _AGY_STEP_HEAD.match(rows[cursor]):
        return cursor - 1
    return None


def _antigravity_working_above(rows, start):
    # Replies can quote the status row. Only the column-0 row on the composer counts (B579).
    index = start - 2
    # A send hint or the queue footer proves a queue. agy 1.5.25 showed one only under its status row, so without
    # that row the screen is an unverified layout, not idle (B1039 review). A bare ▸ row can be a collapsed thought.
    footer = next((row for row in reversed(rows) if row), '')
    queued = _antigravity_footer_hint(footer) in AGY_QUEUE_FOOTERS
    if _antigravity_has_queue_row(rows, start):
        queued = True
        index -= len(_antigravity_queue_rows(rows, start))
    while index >= 0 and AGY_STATUS_TIP.match(rows[index]):
        index -= 1
    if (steps_top := _antigravity_steps_top(rows, index)) is not None:
        index = steps_top
        while index >= 0 and AGY_STATUS_TIP.match(rows[index]):
            index -= 1
    if index < 0 and start >= 2:
        return None  # A queue, tip, or steps checklist reached row zero and may hide the spinner.
    working = index >= 0 and AGY_STATUS_ROW.match(rows[index]) is not None
    return None if queued and not working else working


def _antigravity_screen_activity(plain_screen):
    rows = [row.rstrip() for row in plain_screen.splitlines()]
    if box := _antigravity_composer(rows):
        return _antigravity_working_above(rows, box[0]), True
    return None, False


def antigravity_screen_working(plain_screen):
    """Read Antigravity's status row or return None if the spinner or composer is obscured."""
    working, _ = _antigravity_screen_activity(plain_screen)
    return working


def antigravity_stop_state(plain_screen):
    """B911: True when the spinner row and the footer both show a working turn, False when both show an idle
    composer, None when the composer is hidden or the two disagree."""
    rows = [row.rstrip() for row in plain_screen.splitlines()]
    if not (box := _antigravity_composer(rows)):
        return None
    start, _, footer = box
    hint = _antigravity_footer_hint(footer)
    # A footer with no left hint must be a status agy is known to draw: at 32 columns it cuts the queue hint and no
    # spinner row is readable on a working turn (B1621 review).
    if hint is None and footer and not _antigravity_known_status(footer.strip()):
        return None
    # The queue hint shows exactly when a queued row sits on the composer's top rule (B738 captures).
    queued = _antigravity_has_queue_row(rows, start)
    if queued != (hint in AGY_QUEUE_FOOTERS):
        return None
    working = _antigravity_working_above(rows, start)
    if working == (hint in (AGY_BUSY_HINT, *AGY_QUEUE_FOOTERS)):
        return working
    return None


def antigravity_input_box(lines, *, busy_ok=False):
    """Return the framed composer bounds when the composer can receive input."""
    rows = [row.rstrip() for row in lines]
    if box := _antigravity_composer(rows):
        start, end, footer = box
        working = _antigravity_working_above(rows, start)
        if working is not False and not busy_ok:
            return None
        queue_footer = _antigravity_footer_hint(footer) in AGY_QUEUE_FOOTERS
        if queue_footer and not _antigravity_has_queue_row(rows, start):
            return None
        if working is None and not queue_footer:
            return None
        if footer.startswith(AGY_BUSY_HINT):
            if working is not True:
                return None
            footer = footer.removeprefix(AGY_BUSY_HINT)
        if not INPUT_HINT.search(footer):
            return start, end
        return None

    # Slash completion belongs to the composer. Other choosers can take focus.
    end = next((i for i in reversed(range(len(rows))) if re.fullmatch(r'─{3,}', rows[i])), None)
    if end is None:
        return None
    below = [row for row in rows[end + 1:] if row]
    if (below and below[0].startswith(('> /', '  /')) and below[-1].startswith(AGY_BUSY_HINT)
            and any(row.startswith(AGY_MENU_HINTS) for row in below[1:-1])):
        if (box := _antigravity_composer(rows[:end + 1])) and box[1] == end:
            if _antigravity_working_above(rows, box[0]) is False:
                return box[:2]
    return None


def _unverified_restart_prompt(entry, *, action='restart the tab'):
    name = {'claude': 'Claude', 'codex': 'Codex', 'antigravity': 'Antigravity'}[entry['agent']]
    version = _agent_version(entry)
    changed = f'{name} {version}' if version else f'{"An" if name[0] in "AEIOU" else "A"} {name} update'
    return RuntimeError(f'Tether cannot verify the {name} input box, so it did not {action}. '
                        f'Open the tab to check. {changed} may have changed its screen.')


class _PickerOpen(RuntimeError):
    """The capture showed a picker, where the draft reader expects the input box."""

    def __init__(self, message, *, title=None):
        super().__init__(message)
        self.title = title


# Only a picker identified by the draft reader can confirm its command.
_CODEX_RESUME_TITLE = 'Resume a previous session'
_COMMAND_PICKERS = {
    'claude': {'/model': 'Select model', '/resume': 'Resume session', '/rewind': 'Rewind',
               '/effort': 'Effort', '/mcp': 'Manage MCP servers', '/memory': 'Memory'},
    'codex': {'/model': model_picker.CODEX_MODEL_HEADER, '/resume': _CODEX_RESUME_TITLE},
}


def _draft_picker_title(agent, screen, styled, lines):
    if agent == 'claude':
        if model_picker.picker_open(agent, screen):
            return 'Select model'
        import claude_dialog
        dialog = claude_dialog.parse(styled)
        return dialog['title'] if dialog else None
    if model_picker.codex_kind(screen) == 'models':
        return model_picker.CODEX_MODEL_HEADER
    menu = menu_question(menu_lines(lines), agent) if menu_open(agent, lines) else None
    if (menu and menu['question'] == _CODEX_RESUME_TITLE
            and ' '.join(screen.lower().split()).endswith(model_picker.CODEX_SELECT_HINT)):
        return _CODEX_RESUME_TITLE
    return None


class _DraftRows(list):
    """Visual rows, with the bounds the same snapshot could prove."""

    def __init__(self, rows, *, complete, height, width=None, scrolled=False, exact_codex_wrap=False,
                 claude_wrap=False, claude_shell=False):
        super().__init__(rows)
        self.complete = complete
        self.blank_rows = False  # set for Codex by _captured_draft
        self.height = height
        self.width = width
        self.pane_width = None  # set for Codex by _captured_draft, from the capture that shows these rows
        self.codex_status = None  # set for Codex by _captured_draft: the rows between the frame and the last row
        self.scrolled = scrolled
        self.exact_codex_wrap = exact_codex_wrap
        self.claude_wrap = claude_wrap
        self.stash_waits = self.stash_gone = False  # set for Claude by prompt_draft, from the footer under these rows
        # The first row starts with the "!" that Claude draws as its shell-mode marker: it takes no cell after the marker.
        self.claude_shell = claude_shell
        self.codex_shell = None  # set for Codex by _captured_draft: whether its shell mode does (_codex_shell_screen)


_CODEX_WARNINGS_ONLY = re.compile(r'^\s+⚠ \d+ (?:warnings? · f2 to view|· f2)$')
# When Codex knows the terminal's colors, tmux writes each text color and fill as its own code after bold, dim or reset.
_SGR_COLOURS = r'(?:\x1b\[[34]8;(?:5;\d+|2;\d+;\d+;\d+)m)*'
_CODEX_STYLED_HINT = re.compile(r'\x1b\[(?:\d+;)*1(?:;\d+)*m' + _SGR_COLOURS + r'(?:\?|←|tab|f2|shift\+tab)\x1b\['
                                # Streaming in a narrow pane can leave only the interrupt key.
                                r'|\x1b\[(?:\d+;)*1(?:;\d+)*m' + _SGR_COLOURS + r'esc\x1b\[[0-9;]*m' + _SGR_COLOURS
                                + r'(?: twice)? to interrupt'
                                # At 40 columns with an empty status line: only the colored warning count.
                                r'|% context left(?:\x1b\[[0-9;]*m)* · ⚠ (?:\x1b\[[0-9;]*m)+\d')
_CODEX_STYLED_PROMPT = re.compile(r'^\x1b\[1m(?:\x1b\[[0-9;]*m)*›\x1b\[0m' + _SGR_COLOURS + ' ')
_CODEX_HIDDEN_ROWS = re.compile(r'\x1b\[(?:\d+;)*2(?:;\d+)*m([↑↓])(?:\x1b\[[0-9;]*m)?' + _SGR_COLOURS + r'\s*$')

# Codex 0.177.3 and 0.180.0 take Enter while they start: they hold the message in the box, show this hint and send it
# once when startup ends (rust-v0.177.3 startup_draft_input.rs, chatwidget/startup_submission.rs; B1364).
_CODEX_STARTUP_ROW = re.compile(r'^  Waiting for startup  · esc cancel(?=$|\s{2})')
_CODEX_STYLED_STARTUP = re.compile(r'\x1b\[1mWaiting for startup\x1b\[0m  · \x1b\[1mesc\x1b\[0m cancel')


def _codex_startup_screen(styled):
    """The same screen with the usual hint in place of Codex's startup hint, or None without that exact hint in the
    last row. The caller still checks the frame and every other footer row the usual way."""
    rows = styled.split('\n')
    last = next((index for index in range(len(rows) - 1, -1, -1) if ANSI_SGR.sub('', rows[index]).strip()), None)
    if last is None or not _CODEX_STARTUP_ROW.match(ANSI_SGR.sub('', rows[last]).rstrip()):
        return None
    rows[last], found = _CODEX_STYLED_STARTUP.subn('\x1b[1m?\x1b[0m for shortcuts', rows[last])
    return '\n'.join(rows) if found == 1 else None


_CODEX_STYLED_SHELL = re.compile(r'^(\x1b\[1m\x1b\[38;5;9m(?:\x1b\[48;(?:5;\d+|2;\d+;\d+;\d+)m)?)!(\x1b\[0m' + _SGR_COLOURS
                                 + r')(?: |$)')
_CODEX_STYLED_SHELL_LABEL = re.compile(r'\x1b\[38;5;9mShell mode(?:\x1b\[|$)')


def _codex_shell_screen(styled, width):
    """The same screen with the usual marker and hint in place of the shell-mode ones (codex_shell_rows), or None when
    the marker and the label do not both have their red color too. The rows keep their numbers and the draft its text.
    The caller still checks the frame and the footer the usual way, and must put the "!" back in front of the draft."""
    rows = styled.split('\n')
    lines = [ANSI_SGR.sub('', row) for row in rows]
    usual = codex_shell_rows(lines, width)
    if usual is None:
        return None
    start, last = (index for index, row in enumerate(lines) if usual[index] != row)
    if not (marker := _CODEX_STYLED_SHELL.match(rows[start])) or not _CODEX_STYLED_SHELL_LABEL.search(rows[last]):
        return None
    rows[start] = f'{marker[1]}›{marker[2]} {rows[start][marker.end():]}'
    # The codes in front of this row end the fill of a filled box right above it (_codex_fill_frame), so they stay.
    lead = re.match(r'(?:\x1b\[[0-9;]*m)*', rows[last])[0]
    rows[last] = lead + re.sub(r'^  (←|tab)', '  \x1b[1m\\1\x1b[0m', usual[last])
    return '\n'.join(rows)


def _codex_startup_box(footer):
    """True when these rows below an empty box are the footer of Codex's startup box. That box takes text but no
    pictures: a pasted path stays text, also after the startup (ChatComposerConfig::plain_text in startup_draft.rs, the
    same in 0.170.0 to 0.180.0; B1684). Its hint is only "? for shortcuts" and it has no status. The chat's own box
    always adds "for agents" (enable_agents_navigation in chatwidget/constructor.rs). None: no footer, so no answer."""
    footer = [codex_without_context(row).strip() for row in footer if row.strip()]
    return footer == ['? for shortcuts'] if footer else None


class CodexStarting(RuntimeError):
    """Codex holds a confirmed message until its startup ends. Only the wait after our own Enter reads past this.
    picture: the Codex version whose startup box would keep an uploaded picture as a plain path (B1684)."""

    def __init__(self, picture=None):
        super().__init__(('Codex is still starting and holds a message that it has not sent yet, so Tether typed nothing. '
                          if picture is None else
                          f'{f"Codex {picture}" if picture else "Codex"} is still starting and cannot attach a picture yet, so Tether typed nothing. ')
                         + 'Try again when Codex is ready.')


# These versions use the same textarea and wrapping code, pinned crates, and Unicode 17 tables.
# 0.177.3 (B1358): textarea/wrapping.rs and tui/src/wrapping.rs have the same blobs as 0.172.0, the same
# Cargo.lock versions of ratatui, textwrap and the unicode crates, and Rust 1.99.1. Its textarea.rs edits do not touch
# wrapping or row drawing, and width.rs only adds physical_row_count for history rows. The textarea is still
# pane width - 3, less textarea_right_reserve for an ambient pet: then no row matches and the send refuses.
# 0.180.0 (B1181): the same wrap, crates and Rust, and its paste code keeps the same text. The wide mode for characters
# of ambiguous width is for Windows only. Checked live too (fixtures codex_0.180.0_draft/).
# On each other version submit() refuses a message that wraps, before the paste (_codex_unchecked_refusal, B1181).
CODEX_EXACT_WRAP_VERSIONS = frozenset({'0.170.0', '0.172.0', '0.177.3', '0.180.0'})


def codex_menu_text(message):
    """The kind of Codex menu that this pasted message can open, where Enter picks a menu row instead of sending
    (rust-v0.177.3 and rust-v0.180.0 chat_composer.rs sync_popup_state): 'command' for a leading "/", 'mention' for a
    last word "@file" or "$skill", else ''. The cursor is at the end after a paste, so no other word can open one.
    A first word with a second "/" is a path, which Codex reads as text (slash_input.rs)."""
    words = message.split()
    if not words or message.startswith('!'):  # Shell mode keeps every menu closed (B1287).
        return ''
    return 'command' if words[0].startswith('/') and '/' not in words[0][1:] else 'mention' if words[-1].startswith(('@', '$')) else ''


def codex_paste_text(message):
    """The text to paste for this message. A space after a last word "@file" or "$skill" keeps Codex's menu closed
    (B1672), and Codex trims it when it sends."""
    return message + ' ' if codex_menu_text(message) == 'mention' and not message[-1].isspace() else message


_CODEX_PASTE_LABEL_END = re.compile(r'\[Pasted Content \d+ chars\](?: #\d+)?$')


# The selected row: reversed, or a fill when Codex knows the terminal's background (style/contrast.rs selection_style).
# tmux writes the fill as separate codes: bold, text color, background.
_CODEX_MENU_ROW = re.compile(r'(?:\x1b\[0?m)?\x1b\[(?:0;)?1(?:;7|(?:(?:;|m\x1b\[)38;(?:5;\d+|2;\d+;\d+;\d+))?'
                             r'(?:;|m\x1b\[)48;(?:5;\d+|2;\d+;\d+;\d+))m› ')


def _codex_menu_choice(lines, styled, top):
    """The first word of the selected row in the Codex menu that ends just above row `top`, or None. Other rows and
    wrapped descriptions are indented."""
    for index in range(top - 1, -1, -1):
        if lines[index].startswith('› '):
            return (lines[index][2:].split() or [None])[0] if _CODEX_MENU_ROW.match(styled[index]) else None
        if not lines[index].startswith('  ') or not lines[index].strip():
            break
    return None


# The last row of a panel that took the place of the composer: "/status", "/permissions", "/skills". When its words do not
# fit, "/status" draws a compact row with no word after "esc" (B1683; status_view.rs hints(), the same in rust-v0.177.3
# and rust-v0.180.0). Only that whole row counts, with the default keys. "u usage" shows with a ChatGPT sign-in.
_CODEX_KEY = r'\x1b\[(?:0;)?1m' + _SGR_COLOURS
_CODEX_DIM = r'\x1b\[0;2m' + _SGR_COLOURS
_CODEX_PANEL_LEGEND = re.compile(
    '(?:' + _CODEX_KEY + 'esc' + _CODEX_DIM + ' (?:back|close)'
    + '|^' + _SGR_COLOURS + '  ' + _CODEX_KEY + '←→' + _CODEX_DIM + '  ' + _CODEX_KEY + '↑/↓/j/k' + _CODEX_DIM + '  '
    + _CODEX_KEY + 'c' + _CODEX_DIM + ' all  (?:' + _CODEX_KEY + 'u' + _CODEX_DIM + ' usage  )?' + _CODEX_KEY + 'esc'
    + r')(?:\x1b\[0m)?' + _SGR_COLOURS + '$')


def _codex_panel_open(lines, styled, start, width):
    legend = _CODEX_PANEL_LEGEND.search(styled.rstrip().split('\n')[-1])
    return bool(legend) and not _codex_draft_frame(lines, styled.split('\n'), start, width)


def _codex_unknown_notices(screen, message):
    """How many of Codex's notices on screen say that it does not know this message's command."""
    return ' '.join(screen.split()).count(f"• Unrecognized command '{message.split()[0]}'")


def codex_send_menu(message):
    """What must be true of Codex's menus before Enter sends this message (_codex_blank_hint, _codex_menu_ready)."""
    kind = codex_menu_text(message)
    words = message.split()
    if kind == 'command' and len(words) == 1:
        return 'command'
    if kind == 'mention' or kind and words[-1].startswith(('@', '$')):
        return 'after-space'
    return 'arguments' if kind else True


def _codex_menu_ready(lines, styled, start, end, menu, cursor):
    """True when Enter runs exactly the typed "/command" (B1674; slash_input.rs and slash_argument.rs, rust-v0.177.3 and
    rust-v0.180.0). 'command': the menu is open and Enter runs its selected row, so that row must be the command. A short
    pane hides the menu, which proves nothing. 'arguments': the command menu is closed. A menu of argument values can be
    open, and there Enter sends the typed text. When the box fills the pane, only a cursor past the command's name
    proves that the command menu is closed."""
    top = start - 1
    typed = [row[2:].strip() for row in lines[start:end]]
    choice = _codex_menu_choice(lines, styled, top)
    if menu == 'command':
        return choice is not None and choice.lower() == ''.join(typed).lower()
    if menu != 'arguments':
        return False
    if top < 1:
        name = codex_wrap._display_width('› ' + (typed[0].split() or [''])[0])
        return cursor is not None and (start < cursor[1] < end or cursor[1] == start and cursor[0] > name)
    return not lines[top - 1].strip() or (
        choice is not None and not choice.startswith('/') and choice == (typed[-1].split() or [''])[-1])


def _row_fills(styled):
    """For each styled row: the fill colors under its characters, and the fill at its end. SGR state crosses rows, and
    tmux leaves out the spaces at the end of a row, so a blank filled row has no characters."""
    fill, rows = None, []
    for row in styled:
        under = set()
        for part in re.split(r'(\x1b\[[0-9;]*m)', row):
            if ANSI_SGR.fullmatch(part):
                codes = [int(code or 0) for code in part[2:-1].split(';')]
                at = 0
                while at < len(codes):
                    code, size = codes[at], 1
                    if code in (38, 48, 58) and at + 1 < len(codes):
                        size = {5: 3, 2: 5}.get(codes[at + 1], 2)
                    if code in (0, 49):
                        fill = None
                    elif code == 48 or 40 <= code <= 47 or 100 <= code <= 107:
                        fill = tuple(codes[at:at + size])
                    at += size
            elif part:
                under.add(fill)
        rows.append((under, fill))
    return rows


def _codex_fill_frame(lines, styled, start):
    """The composer that Codex fills when it can read the terminal background (B1681; user_message_style in
    chat_composer.rs of 0.177.3 and 0.180.0), with the same three answers as codex_frame_state. (top, bottom): the blank
    padding rows of the exact box. (): no fill touches the composer. None: a fill is present but is not the exact box.
    One fill must cover the row above the prompt marker and every row down to the status row, and nothing outside
    them: not the row above the box, and no cell from the status row to the end of the screen. Typed text cannot set a
    fill, so a typed status row cannot end the box. A message in the chat has the same fill and a blank row below it.
    A draft that fills the full height leaves no row for the status (B1685, _codex_composer_full): then the box ends on
    the last row of the screen. Only _codex_blank_hint accepts it for a write."""
    rows = _row_fills(styled)[:len(lines)]
    if not any(end or under - {None} for under, end in rows[max(start - 1, 0):]):
        return ()
    fill = rows[start - 1][1] if start else None
    if fill is None or (fill[:2], len(fill)) not in (((48, 5), 3), ((48, 2), 5)) or lines[start - 1].strip():
        return None

    def filled(index, colour):
        return rows[index] == ({colour} if lines[index] else set(), colour)

    status = next((index for index in range(start, len(lines)) if not filled(index, fill)), None)
    if status is None and _codex_composer_full(lines, start):
        status = len(lines)
    if (not filled(start - 1, fill) or start > 1 and rows[start - 2][1] == fill
            or status is None or status < start + 2 or lines[status - 1].strip()
            or status < len(lines) and not lines[status].strip()
            or not all(filled(index, None) for index in range(status, len(lines)))):
        return None
    return start - 1, status - 1


def _codex_draft_frame(lines, styled, start, width):
    """codex_frame_state, or the filled box (_codex_fill_frame) when no rule touches the composer."""
    frame = codex_frame_state(lines, start, width)
    return _codex_fill_frame(lines, styled, start) if frame == () else frame


def _codex_composer_full(lines, start):
    """True when the box and its footer have the most rows that Codex allows (composer_height_limit in side_pane.rs of
    0.177.3 and 0.180.0). Only then does an idle tab leave out footer rows. A starting tab has no footer at any height."""
    height = len(lines)
    return height - (start - 1) == min(max(height * 2 // 3, 8), height)


def _codex_status_block(lines, start, end, idle_status, styled=None):
    """The status rows below a framed draft when no hint is on the screen, else None. The footer's last row is blank, or
    with a picture attached Codex leaves that row out (B1675, footer rows in composer_layout.rs of 0.177.3 and 0.180.0).
    A hint such as "Paste pending.", which blocks Enter, would then be the last row, and Codex wraps the status at any
    word, so its text proves nothing. The rows must be idle_status: the ones above the hint in the empty box that this
    send started from. A tall draft leaves one footer row or none (B1685, _codex_composer_full). A hint takes one row
    before the status gets any (FooterLayout::allocate), so when that row is the status there is no hint. The caller
    checks that it is. No row at all is an empty list, and only the filled box can show that. "Paste pending." has no
    row there either, so a picture is refused. A short pane can give the status two rows down to the last one, although
    the empty box cut it to one (B1728, _codex_status_wrapped)."""
    below = lines[end + 1:]
    picture = re.search(r'\[Image\s+#\d+\]', ' '.join(row.strip() for row in lines[start:end]))
    if _codex_composer_full(lines, start) and (
            len(below) == 1 and below[0].strip() or not below and not lines[end].strip() and not picture):
        return below
    if below and not below[-1].strip():
        return below[:-1] or None
    return (below if below == idle_status and picture
            or _codex_status_wrapped(below, idle_status, styled and styled[end + 1:]) else None)


def _codex_status_wrapped(below, idle_status, styled=None):
    """True when these two or more rows down to the last row of the screen are all status. A hint leaves the status one
    row less (FooterLayout::allocate), so it cannot stand below the rows of the empty box, or below text that this box
    cut off. Four cases pass (the last one below); three need only the text: the rows are the empty box's status rows; they are its first rows, and the last one is
    cut with "…" (a status of three or more rows that now has two); or that box cut its one row with "…" and these two
    rows go on past the cut with the same text. There Codex wraps at a word or inside a long one, so blanks are not
    compared. When the first of the two holds all the text before the cut, the text proves nothing about the second.
    The fourth case needs styled, the same rows with their colours (B1762): one row more than the empty box, whose last
    row shows all that the box cut there, without "…". A hint would have left that row cut. The new row must also go on
    in the colour that ends it: blocking hints are dim, and a separator has the colour of other hints, so neither
    proves it."""
    if len(below) < 2 or not idle_status or not below[-1].strip():
        return False
    if below == idle_status:
        return True
    if styled and len(below) == len(idle_status) + 1:
        above, shown = below[-2].rstrip(), idle_status[-1].rstrip()
        if (below[:-2] == idle_status[:-1] and shown.endswith('…') and shown[:-1].strip()
                and above.startswith(shown[:-1].rstrip()) and not above.endswith(('…', '·'))
                and _codex_same_ink(styled[len(below) - 2], styled[len(below) - 1])):
            return True
    if len(below) < len(idle_status):
        last = below[-1].rstrip()
        return (below[:-1] == idle_status[:len(below) - 1] and last.endswith('…') and bool(last[:-1].strip())
                and idle_status[len(below) - 1].startswith(last[:-1]))
    if len(below) != 2 or len(idle_status) != 1:
        return False
    cut = ''.join(idle_status[0].split())
    rows = [''.join(row.split()) for row in below]
    return (cut.endswith('…') and len(cut) - 1 > len(rows[0])
            and ''.join(rows).startswith(cut[:-1]))


def _codex_same_ink(above, below):
    """True when the text of the styled row below starts in the colour sequence that ends the row above."""
    colour = re.search(r'(\x1b\[(?:38;[0-9;]+|3[0-7]|9[0-7])m)[^\x1b]*(?:\x1b\[(?:0|39|49)m)*$', above.rstrip())
    return colour is not None and re.match(r'(?:\x1b\[(?:0|39|49)m)*  ' + re.escape(colour[1]) + r'\S', below) is not None


def _codex_context_alone(rows, width):
    """True when these rows below a draft are only the context at the right edge, where an empty status line and no hint
    leave it (B1692). A hint such as "Paste pending." would stand on its left."""
    return (len(rows) == 1 and width is not None and len(rows[0].rstrip()) == width - 2
            and re.fullmatch(r' {3,}\d{1,3}% context left', rows[0].rstrip()) is not None)


def _codex_goal_alone(row, width):
    """True when the hint row is only a goal label that ends at the right edge, with the context or the warnings (B1815).
    A hint would stand on its left."""
    found = CODEX_GOAL.match(row.rstrip())
    return found is not None and not found[1] and width is not None and len(row.rstrip()) == width - 1


def _codex_narrow_goal(styled, width):
    """styled with the usual hint in place of a goal label that stands alone below an empty box, for a read before a
    write. In a narrow pane "← for agents" does not fit beside a label such as "Pursuing goal (10s) · ⚠ 1". Codex also
    leaves it out while a popup is open or the composer is disabled, so all of this must hold: the hint does not fit
    (Row::width and hint_area in passive_hints.rs: two columns on the left and one on the right stay free, and one
    space is enough between the sides), the box has its frame, its marker is bold, and it shows only the dim
    placeholder. A popup needs typed text."""
    rows = styled.split('\n')
    lines = [ANSI_SGR.sub('', row) for row in rows]
    last = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip()), None)
    if (last is None or not _codex_goal_alone(lines[last], width)
            or len('← for agents ') + len(lines[last].strip()) <= width - 3):
        return styled
    start = next((i for i in range(last - 1, -1, -1) if lines[i].startswith(PROMPT_MARKERS['codex'])), None)
    marker = _CODEX_STYLED_PROMPT.match(rows[start]) if start is not None else None
    frame = _codex_draft_frame(lines, rows, start, width) if marker else None
    if not frame or frame[1] != start + 1 or not rows[start].startswith('\x1b[2m', marker.end()):
        return styled
    rows[last] = '  \x1b[1m←\x1b[0m for agents'
    return '\n'.join(rows)


def _codex_blank_hint(lines, styled, start, frame, cursor, width, menu=True, idle_status=None):
    """True when the status block alone proves the box (B1669): Codex 0.177.3 and 0.180.0 leave the hint row blank for a
    draft in an idle tab with no warnings. frame: from _codex_draft_frame. cursor: from _capture_with_cursor, so the
    last row of the screen is the hint row, and a hint ("ctrl+c again to quit", "reverse-i-search:") would fill it. A
    draft with a picture has no hint row (_codex_status_block). With an empty status line the context stands alone on the
    hint row (_codex_context_alone), and so does the label of a goal that runs no turn now (_codex_goal_alone). Codex
    indents typed rows, so they cannot close the frame. An open menu blanks the hint too, and a short pane can hide the
    menu, so the cursor must be in or after the draft's last word. menu (codex_send_menu): with 'after-space' that word
    can open a menu, so the cursor must be past it, or the draft must be a pasted-text label. A "/command" can have its
    own menu open (_codex_menu_ready)."""
    top, end = frame
    goal = _codex_goal_alone(lines[-1], width)
    if goal:
        lines = [*lines[:-1], '']
    below = _codex_status_block(lines, start, end, idle_status, styled)
    before = lines[end - 1].rstrip()
    if menu != 'after-space' or _CODEX_PASTE_LABEL_END.search(before):
        before = re.sub(r'\S+$', '', before)  # The last row, up to its last word.
    elif not before and (lines[end - 1].rstrip(' ') or codex_wrap._display_width(lines[end - 2].rstrip())
                         >= width - 1):
        # The word fills the row above, or a wide space (U+3000) after it wrapped, so the start of this row is still
        # the end of the word.
        before = '  '
    marker = _CODEX_STYLED_PROMPT.match(styled[start])  # A disabled composer has a dim marker, an empty one dim text.
    # Codex places the cursor by its own widths: an emoji such as U+26A0 U+FE0F has two columns there.
    return (cursor is not None and cursor[1] == end - 1 and cursor[0] > codex_wrap._display_width(before)
            and marker is not None
            and not styled[start].startswith('\x1b[2m', marker.end()) and ''.join(lines[start:end])[1:].strip() != ''
            and (not (top and lines[top - 1].strip()) or _codex_menu_ready(lines, styled, start, end, menu, cursor))
            and (_codex_context_alone(lines[end + 1:], width)
                 or goal and end + 2 == len(lines)
                 or below == []
                 or below is not None and 0 < len(below) <= 5 and all(CODEX_FOOTER_INDENT.match(row) for row in below)
                 and CODEX_STATUS_START.match(below[0].strip()) is not None))


def _codex_draft_end(lines, styled, start, *, read_only=False, width=None, cursor=None, menu=False, idle_status=None):
    # The blank just above the contiguous footer is outside the composer. Earlier blank rows are content.
    frame = _codex_draft_frame(lines, styled, start, width)
    if frame is None:
        return None
    if frame and _codex_blank_hint(lines, styled, start, frame, cursor, width, menu, idle_status):
        return frame[1]
    if frame and frame[1] == len(lines) - 1 and not lines[frame[1]].strip():
        return None  # A filled box with no footer (B1685): the checks below, also for a "/command", need a footer.
    lines = codex_unframed(lines, start, width)
    last = next((index for index in range(len(lines) - 1, start, -1) if lines[index].strip()), start)
    end = frame[1] if frame else next((index for index in range(last - 1, start, -1) if not lines[index].strip()), start)
    if end == start:
        return None
    hint = _codex_hint(lines[last])
    # Typed text can spell a footer hint. Codex styles the key, even while the composer is full.
    if not read_only and ANSI_SGR.search(styled[start]) and not _CODEX_STYLED_HINT.search(styled[last]):
        slash_menu = (lines[start][1:].lstrip().startswith('/') and start >= 2
                      and (_codex_menu_ready(lines, styled, start, end, menu, cursor) if menu
                           else '\x1b[1;7m' in styled[start - 2]))
        if not slash_menu:
            return None
        return end if codex_input_box(lines, start, end, slash_menu=True) else None
    normalized = lines[:last] + [hint]
    return end if codex_input_box(normalized, start, end) else None


def _codex_margin_marks(lines, styled, start, end, width):
    # Codex rust-v0.172.0 chat_composer.rs:4781–4799 reserves the last column for
    # a dim ↑ on the first visible row and a dim ↓ on the last visible row.
    positions = {(start, '↑'), (end - 1, '↓')}
    hidden = {}
    for index in range(start, end):
        columns = _terminal_columns(lines[index].rstrip())
        if columns <= width + 2:
            continue
        mark = _CODEX_HIDDEN_ROWS.search(styled[index])
        if columns != width + 3 or not mark or (index, mark[1]) not in positions:
            return {}, False
        hidden[index] = mark
    return hidden, True


class UnverifiedBox(RuntimeError):
    """The Claude input box has no closing rule Tether can verify, so its last draft row is unknown."""


EXACT_DRAFT_PLACEHOLDER = re.compile(r'\[(?:Pasted text #\d+(?: [^\]\n]*)?|Pasted Content [^\]\n]+|Image #\d+)\]')


def input_ready(entry, run=subprocess.run):
    """Whether the screen shows an input box that a send can read (B1739)."""
    try:
        prompt_draft(entry, run)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False
    return True


def prompt_draft(entry, run=subprocess.run, *, read_only=False, verified_box=False, raw_codex=False,
                 busy_ok=False, _size_retry=True, _known_box=False, _idle_facts=None, _blank_hint=False,
                 _startup=False):
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        if read_only:
            return []
        _refuse_acp_screen_write(entry)
    # One styled snapshot binds text and attributes to the same screen redraw.
    agent = entry['agent']
    width = None
    exact_codex_wrap = False
    version = entry.get('agent_version')
    pane_width = cursor = None
    if agent == 'codex':
        # The pane width binds the frame's rules (codex_frame_state) and, on CODEX_EXACT_WRAP_VERSIONS, the wrap.
        def read():
            return _capture_with_cursor(entry, run) if _blank_hint else (*capture_with_width(entry, run), None)

        styled, pane_width, cursor = read() if read_only else _codex_follow_latest(entry, run, read)
        if pane_width is not None and not read_only:
            if isinstance(version, str) and version.removeprefix('v') in CODEX_EXACT_WRAP_VERSIONS:
                width = pane_width - 3  # Two columns for the marker and one on the right.
                exact_codex_wrap = width > 0
        if not read_only and (starting := _codex_startup_screen(styled)) is not None:
            if not _startup:
                raise CodexStarting()
            try:
                # No resize: that would read a second screen, which may be past the startup.
                draft = _captured_draft(entry, run, starting, read_only=False, _size_retry=False, width=width,
                                        exact_codex_wrap=exact_codex_wrap, pane_width=pane_width)
            except PaneTooSmall as exc:  # Only the box is missing, perhaps for one frame, so a wait may look again.
                raise RuntimeError('Cannot find the Codex input box while Codex starts.') from exc
            draft.starting = True
            return draft
    elif agent == 'antigravity':
        styled = capture(entry, run, styled=True, join_wrapped=True)
    else:
        styled = capture(entry, run, styled=True)
    return _captured_draft(entry, run, styled, read_only=read_only, verified_box=verified_box, raw_codex=raw_codex,
                           busy_ok=busy_ok, _size_retry=_size_retry, width=width, exact_codex_wrap=exact_codex_wrap,
                           known_box=_known_box, idle_facts=_idle_facts, pane_width=pane_width, cursor=cursor,
                           menu=_blank_hint)


def _input_draft_complete(agent, rows):
    return (getattr(rows, 'complete', True)
            and not any(EXACT_DRAFT_PLACEHOLDER.search(row) for row in rows)
            and not _collapsed_draft(rows, agent))


class InputDraftUnreadable(ScreenPromptChanged):
    """The screen around the input box is not one Tether knows, so the box may still hold text."""

    def __init__(self, entry):
        RuntimeError.__init__(self, str(_unverified_restart_prompt(entry, action='use the draft')))


def _input_draft_entry(entry):
    # The same version `submit` resolves, so the card and its action use the reader that sending uses.
    if entry.get('agent') != 'codex':
        return entry
    return dict(entry, agent_version=(_agent_version(entry) or '').removeprefix('v'))


def input_draft(entry, run=subprocess.run, *, strict=False):
    """Read the visible input without changing the pane. None: an empty box, or with strict=False an unreadable
    screen. With strict=True an unreadable screen raises InputDraftUnreadable, so an action never reads it as empty."""
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        return None
    entry = _input_draft_entry(entry)
    try:
        rows = prompt_draft(entry, run, _size_retry=False, _known_box=True)
    except RuntimeError as exc:
        if strict:
            raise InputDraftUnreadable(entry) from exc
        return None
    agent = entry['agent']
    if not any(rows) and not (agent == 'antigravity' and getattr(rows, 'blank_rows', False)):
        return None
    complete = _input_draft_complete(agent, rows)
    token = hashlib.sha1(json.dumps([agent, rows, complete]).encode()).hexdigest()[:20]
    first = next((row.lstrip() for row in rows if row.strip()), '')
    # Antigravity Send and Clear have no live check yet (B1172): its card offers Open terminal only.
    return {'rows': list(rows), 'complete': complete, 'token': token, 'command': first.startswith(('/', '!')),
            'keys': agent != 'antigravity'}


def _refuse_claude_question(entry, styled):
    """Refuse while a numbered Claude dialog has the focus. The input box can still show next to it, empty or with a
    draft, but Claude drops a paste there and Enter answers the dialog (B1407)."""
    if not choice_state.claude_question_open(styled):
        return
    if choice_state.claude_confirm_menu(styled) or choice_state.ask_review_346(styled):
        raise _PickerOpen('Claude is asking you to pick an option. Answer it above, then send again.')
    version = _agent_version(entry)
    raise _PickerOpen('Claude shows a question that Tether cannot read, so Tether typed nothing. Open the terminal '
                      f'to answer it, then send again. {f"Claude {version}" if version else "A Claude update"} '
                      'may have changed its screen.')


def _captured_draft(entry, run, styled, *, read_only, verified_box=False, raw_codex=False,
                    busy_ok=False, _size_retry=True, exact=False, width=None, exact_codex_wrap=False,
                    known_box=False, idle_facts=None, pane_width=None, cursor=None, menu=False):
    agent = entry['agent']
    codex_shell = _codex_shell_screen(styled, pane_width) if agent == 'codex' else None
    styled = codex_shell or styled
    if agent == 'codex' and not read_only and idle_facts is None:
        styled = _codex_narrow_goal(styled, pane_width)
    screen = ANSI_SGR.sub('', styled)
    if known_box and any(separator in screen for separator in EXTRA_LINE_BREAKS):
        raise _unverified_restart_prompt(entry, action='use the draft')
    # The agent finds agy's own file questions too (B1359): a send never goes under a file chooser.
    if approval(screen, agent=agent) or (known_box and agent == 'antigravity' and antigravity_approval(screen)):
        raise RuntimeError('Respond to the pending approval before sending a message.')
    if agent == 'claude' and (picker := cursor_picker(screen, rows_below=True)):
        title = picker['title']
        raise _PickerOpen(f'Claude has the {title} picker open. Choose an item or press Esc in the card.', title=title)
    markers = PROMPT_MARKERS[agent]
    lines = screen.removesuffix('\n').split('\n') if agent != 'antigravity' else screen.splitlines()
    if agent == 'claude':
        start = claude_prompt_row(lines, styled)  # the shell row must also match its colours before any key
    else:
        start = next((i for i in reversed(range(len(lines))) if lines[i].startswith(markers)), None)
    if menu == 'command' and _codex_panel_open(lines, styled, start, pane_width):
        raise _PickerOpen('Codex has a panel open. Close it in the tab, then send again.',
                          title=_draft_picker_title(agent, screen, styled, lines))
    # The "!" of a shell-mode draft is the marker; the rows below put it back so the draft reads as typed.
    shell = codex_shell is not None or agent == 'claude' and start is not None and lines[start].startswith('!')
    if start is None:
        # On a fresh Claude tab, the model picker has only indented markers and no chat history.
        if agent == 'claude' and model_picker.picker_open(agent, screen):
            raise _PickerOpen('Claude is asking you to pick an option. Answer it above, then send again.',
                              title='Select model')
        if agent == 'claude':
            _refuse_claude_question(entry, styled)
        if not _size_retry:
            raise PaneTooSmall(SIZE_HELP)
        reason = small_pane_reason(entry, run)
        if reason:
            if read_only:
                raise PaneTooSmall(reason)
            # Tether owns agent window sizes (window_size.py); a small client may have shrunk this one.
            window_size.apply(run)
            time.sleep(.1)  # Let the agent redraw its input after SIGWINCH.
            return prompt_draft(entry, run, verified_box=verified_box, raw_codex=raw_codex,
                                busy_ok=busy_ok, _size_retry=False)
        name = {'claude': 'Claude', 'codex': 'Codex', 'antigravity': 'Antigravity'}[agent]
        raise RuntimeError(f'Cannot find the {name} input box on screen. '
                           'Open the pane in Terminals to see what it shows.')
    if agent == 'antigravity':
        box = antigravity_input_box(lines, busy_ok=busy_ok)
        if box is None:
            if not busy_ok and antigravity_input_box(lines, busy_ok=True):
                raise RuntimeError(AGY_WORKING)
            if read_only:
                raise _unverified_restart_prompt(entry)
            raise RuntimeError(agy_unverified_box(entry))
        start, end = box
    claude_box = agent == 'claude' and claude_input_box(lines, start)
    if (agent != 'antigravity' and not claude_box
            and (re.match(r'\s*\d+[.)]\s', lines[start][1:]) and menu_question(lines[start:])
                 or re.match(r'^[>❯›»]\s+\S', lines[start]) and INPUT_HINT.search(joined_lines(lines[start + 1:])))):
        # Codex marks the chosen row of a menu ("› 1. Review hooks") the same way as its input line.
        name = {'claude': 'Claude', 'codex': 'Codex'}[agent]
        raise _PickerOpen(f'{name} is asking you to pick an option. Answer it above, then send again.',
                          title=_draft_picker_title(agent, screen, styled, lines))
    if agent == 'claude':
        _refuse_claude_question(entry, styled)
    if read_only and agent == 'claude' and not claude_box:
        raise _unverified_restart_prompt(entry)
    if (verified_box or known_box) and agent == 'claude' and not claude_box:
        # A draft row that starts with a box character would otherwise end the draft early (B572).
        raise UnverifiedBox('Cannot verify the Claude input box on screen. '
                            'Open the pane in Terminals to see what it shows.')
    frame = _codex_draft_frame(lines, styled.split('\n'), start, pane_width) if agent == 'codex' else ()
    if frame is None or (frame and pane_width is None and (exact or not read_only)):
        # A rule that is not the exact frame, or a frame without the measured pane width: refuse before any
        # legacy or narrow fallback reads it (B1323). An exact read decides a close, which ends the pane.
        raise _unverified_restart_prompt(entry, **({} if read_only else {'action': 'use the draft'}))
    if menu in ('command', 'arguments') and lines[start][1:].lstrip().startswith('/') and not _codex_menu_ready(
            lines, styled.split('\n'), start, frame[1] if frame else _codex_composer_end(lines, start, pane_width),
            menu, cursor):
        raise _unverified_restart_prompt(entry, action='use the draft')  # Enter could run another command.
    if (verified_box or raw_codex) and agent == 'codex':
        if codex_composer_row(lines, pane_width) != start and not (
                menu and frame and _codex_blank_hint(lines, styled.split('\n'), start, frame, cursor, pane_width,
                                                     menu, entry.get('codex_idle_status'))):
            raise _unverified_restart_prompt(entry)
        if raw_codex:
            return codex_draft_rows(entry, styled, lines, start, raw=True, width=pane_width, shell=shell)
    scrolled = scroll_margin = False
    codex_box = None
    if read_only and agent == 'codex':
        end = _codex_composer_end(lines, start, pane_width)
        hinted = _codex_hint_mapped(lines, end, warnings_only=True)
        if exact:
            hinted = ['  ? for shortcuts' if CODEX_VIEW_HINT.fullmatch(row.rstrip()) else row for row in hinted]
        if (not codex_input_box(hinted, start, end, width=pane_width)
                or any(_CODEX_HIDDEN_ROWS.search(row) for row in styled.split('\n')[start:end])):
            raise _unverified_restart_prompt(entry)
    elif agent == 'codex':
        styled_rows = styled.split('\n')
        bounds = _codex_draft_end(lines, styled_rows, start, read_only=read_only, width=pane_width, cursor=cursor,
                                  menu=menu, idle_status=entry.get('codex_idle_status'))
        rule = (frame[1] if frame and bounds is None and not read_only and idle_facts is None
                and claude_input_box(lines, start) else None)
        # Some narrow Codex screens have the verified frame (codex_frame_state) and nothing below its closing rule.
        # Codex 0.177.3 draws the same frame with its footer below it: when that footer did not verify, the box
        # stays unverified, and a write refuses before its first key.
        if rule is not None and not any(row.strip() for row in lines[rule + 1:]):
            bounds = rule
            if not exact_codex_wrap:
                width = _terminal_columns(lines[bounds].rstrip()) - 3
        elif frame and bounds is None and not read_only:
            raise _unverified_restart_prompt(entry, action='use the draft')
        footerless = (bounds is None and not read_only and _CODEX_STYLED_PROMPT.match(styled_rows[start])
                      and start + 1 < len(lines) - 1 and lines[-2].strip() and lines[-1] == ''
                      and all(not row or row.startswith('  ') for row in lines[start + 1:-1]))
        hidden = {}
        known_margin = True
        if bounds is not None:
            hidden = {index: match for index in (start, bounds - 1)
                      if (match := _CODEX_HIDDEN_ROWS.search(styled_rows[index]))}
        if width is not None and (footerless or hidden):
            hidden, known_margin = _codex_margin_marks(lines, styled_rows, start,
                                                       bounds if bounds is not None else len(lines) - 1, width)
        # The margin must prove that rows are hidden above and that the visible rows reach the end.
        scrolled = (not read_only and width is not None and known_margin and bool(hidden)
                    and all(match[1] == '↑' for match in hidden.values()))
        if footerless and scrolled:
            bounds = len(lines) - 1
        if known_box and bounds is None and not footerless:
            raise _unverified_restart_prompt(entry, action='use the draft')
        scroll_margin = bool(hidden) or not known_margin
        complete = bounds is not None and not scroll_margin
        if complete:
            codex_box = (start, bounds)
        end = bounds if bounds is not None else next((i for i in range(start + 1, len(lines))
                                                      if not lines[i].strip() or lines[i].lstrip().startswith('─')), len(lines))
        if not read_only:
            for index, match in hidden.items():
                lines[index] = ANSI_SGR.sub('', styled_rows[index][:match.start()]).rstrip()
    elif agent == 'claude':
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith('─')), len(lines))
        complete = claude_box
        if complete:
            width = _terminal_columns(lines[end].rstrip()) - 4  # Two columns on each side.
    if idle_facts is not None and ((agent == 'codex' and codex_box is None)
                                  or not _idle_status_rows(agent, screen, *idle_facts, codex_box=codex_box)):
        raise InputDraftNotReady(entry)
    if exact:
        if EXACT_DRAFT_PLACEHOLDER.search('\n'.join(lines[start:end])):
            raise DraftError('The terminal draft cannot be copied exactly.')
        rows = _prompt_draft_rows(entry, styled, lines, start, end, read_only=read_only, shell=shell)
        nonempty = [row for row in rows if row]
        # Claude uses a nonbreaking space after the marker. Keep any whitespace after that separator.
        separators = (' ', '\xa0') if agent == 'claude' else (' ',)
        if nonempty and (len(nonempty) != 1 or lines[start][1:2] not in separators
                         or '!' * shell + lines[start][2:].rstrip() != nonempty[0]):
            raise DraftError('The terminal draft cannot be copied exactly.')
        return rows

    if read_only or agent == 'antigravity':
        return _prompt_draft_rows(entry, styled, lines, start, end, read_only=read_only, shell=shell)
    rows = _visual_draft_rows(styled, lines, start, end, complete=complete, width=width,
                              scrolled=scrolled, exact_codex_wrap=exact_codex_wrap,
                              scroll_margin=scroll_margin, agent=agent, shell=shell)
    rows.blank_rows = agent == 'codex' and not shell and codex_blank_only(lines, start, end)
    if agent == 'codex':
        rows.codex_shell = codex_shell is not None
    rows.pane_width = pane_width
    if agent == 'claude':
        rows.stash_waits = _claude_stash_waits(lines[end + 1:])  # This capture's footer, also after a resize.
        rows.stash_gone = _claude_stash_gone(lines[end + 1:])
    if agent == 'codex' and frame and complete:
        last = next(index for index in range(len(lines) - 1, -1, -1) if lines[index].strip())
        rows.codex_status = lines[end + 1:last]
    if agent == 'codex' and complete and not draft_present(rows):  # Also without the frame, for example in a redraw.
        rows.codex_startup = _codex_startup_box(lines[end:] if not frame else lines[end + 1:])
    return rows


def _visual_draft_rows(styled, lines, start, end, *, complete, width, scrolled, exact_codex_wrap,
                       scroll_margin, agent, shell=False):
    if agent == 'claude' and styled.split('\n')[end - 1].endswith('\x1b[7m \x1b[0m'):
        # Claude 2.1.337 draws a reverse-video cursor in a new cell at the end of the text.
        lines[end - 1] = lines[end - 1].removesuffix(' ')
    first = lines[start][1:]
    aligned = not first or first.startswith((' ', '\xa0'))
    first = first[1:] if first.startswith((' ', '\xa0')) else first
    continuation = lines[start + 1:end]
    aligned = aligned and all(not row or row.startswith('  ') for row in continuation)
    draft = _DraftRows(['!' * shell + first, *(row.removeprefix('  ') for row in continuation)],
                       complete=complete and aligned, width=width, height=len(lines),
                       scrolled=scrolled and aligned, exact_codex_wrap=exact_codex_wrap,
                       claude_wrap=agent == 'claude', claude_shell=shell and agent == 'claude')
    complete = draft.complete
    if scroll_margin and not any(draft):
        raise DraftError('There is an unsent draft in the agent input. Clear it, then send again.')
    # A shell-mode box is never empty: its "!" is a typed draft, and a plain message sent into it would run in the shell.
    if (any(draft) and not shell and not scroll_margin and not _collapsed_draft(draft, agent)
            and placeholder_text(styled, lines[start][0], start=start, end=end) is not None):
        return _DraftRows([], complete=complete, height=len(lines), width=width)
    if not ANSI_SGR.search(styled) and ((agent == 'codex' and draft == ['Ask Codex to do anything'])
                                      or (agent == 'claude' and draft == ['Press up to edit queued messages'])):
        return _DraftRows([], complete=complete, height=len(lines), width=width)
    return draft


def codex_blank_only(lines, start, end):
    """True when the Codex composer rows start..end hold a draft of blanks only (B1323). Every captured empty composer
    is one row that shows the placeholder. Codex drops the placeholder once the draft holds a space, so a bare prompt
    row is a draft of spaces, and a blank row below it is a typed newline. A paste or a pulled-back message would join
    or replace either. A wrapped placeholder has no blank row."""
    return not lines[start][1:].strip() or any(not lines[index].strip() for index in range(start + 1, end))


def codex_draft_rows(entry, styled, lines, start, *, raw=False, width=None, shell=False):
    """Read a verified composer. Raw rows retain indentation, or are None if the view is clipped or malformed.
    shell: the marker in lines stands for a shell-mode "!" (_codex_shell_screen)."""
    shell = shell or lines[start].startswith('!')
    end = _codex_composer_end(lines, start, width)
    draft = _prompt_draft_rows(entry, styled, lines, start, end, shell=shell)
    if not raw or not any(draft):
        return draft
    rows = lines[start:end]
    if (rows[0][1:2] != ' ' and not (shell and len(rows[0]) == 1) or rows[0].endswith('↑')
            or any(not row.startswith('  ') for row in rows[1:])
            or any(row.endswith('↓') for row in rows)):
        return None
    return ['!' * shell + rows[0][2:].rstrip(), *(row[2:].rstrip() for row in rows[1:])]


def _prompt_draft_rows(entry, styled, lines, start, end, *, read_only=False, shell=False):
    agent = entry['agent']
    first = '!' + lines[start][2:].rstrip() if shell else lines[start][1:].strip()
    draft = [first, *(line.strip() for line in lines[start + 1:end])]
    if shell:
        return draft  # A shell-mode box is never empty (see _visual_draft_rows).
    has_text = any(draft)
    if has_text:
        if agent == 'antigravity':
            rule = lines[start - 1].rstrip() if start > 0 else ''
            width = len(rule) if re.fullmatch(r'─{3,}', rule) else None
            if _antigravity_placeholder_text(styled, lines[start][0], start=start, end=end, width=width) is not None:
                return []
            draft = _antigravity_count_rows(styled, lines, start, draft)
        elif placeholder_text(styled, lines[start][0], start=start, end=end) is not None:
            return []
    if read_only and agent != 'claude':
        if not has_text:
            if agent == 'antigravity':
                comp = _antigravity_composer([line.rstrip() for line in lines])
                if comp and comp[0] == start and comp[1] == end and comp[2].startswith('? for shortcuts'):
                    # agy draws no placeholder in default mode or after a turn. Its verified idle footer proves an empty draft.
                    return []
            raise _unverified_restart_prompt(entry)
        return draft
    # Older unstyled captures have no attributes. Retain only their exact known hints.
    if not ANSI_SGR.search(styled) and ((agent == 'codex' and draft == ['Ask Codex to do anything'])
                                      or (agent == 'claude' and draft == ['Press up to edit queued messages'])):
        return []
    return draft


AGY_COUNT_ROW = re.compile(r'([↑↓]) \d+ more lines?')
AGY_COMPOSER_ROWS = 20


def _antigravity_count_rows(styled, lines, start, draft):
    """B1040: agy 1.5.30 shows at most 20 text rows in its composer. For a longer draft it adds '↑ N more lines' above
    them and '↓ N more lines' below, both in SGR 90 (fixtures/antigravity_1.5.30_capped/). Drop the count rows the
    styles prove and mark the rows incomplete. A row that only looks like one stays text. It marks the draft
    incomplete only in a full composer, where agy may have drawn a count row another way."""
    if len(draft) < 2:
        return draft
    styled_rows = styled.splitlines()
    candidates = []
    for index, arrow, lead in ((len(draft) - 1, '↓', '  '), (0, '↑', '> ')):
        match = AGY_COUNT_ROW.fullmatch(draft[index])
        if match and match[1] == arrow:
            row = start + index
            drawn = styled_rows[row] if row < len(styled_rows) else ''
            candidates.append((index, lines[row].rstrip() == lead + match[0]
                               and re.search('\x1b\\[90m' + re.escape(match[0]) + '\x1b\\[39m *$', drawn)))
    verified = [index for index, styled_match in candidates if styled_match]
    if not verified and len(draft) - len(candidates) < AGY_COMPOSER_ROWS:
        return draft  # typed text in a composer that is not full
    if not candidates:
        return draft
    rows = _DraftRows([row for index, row in enumerate(draft) if index not in verified], complete=False,
                      height=len(lines))
    # Only count rows and blank rows: the hidden rows hold the text, so the input is not empty.
    rows.blank_rows = not any(rows)
    return rows


CLAUDE_DRAFT_WHITESPACE = re.compile(r'[ \t\n]*')


def _claude_transcript_mark(entry):
    """Where the transcript ends now, and which file that is: (device, inode, size). None when it cannot be read."""
    try:
        info = os.stat(path) if (path := entry.get('transcript')) else None
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size) if info else None


def _claude_draft_records(path, thread, markers, *, offset):
    """Records written after `offset`: a byte offset, or a (device, inode, size) mark that must name this same file.
    A replaced or shortened file yields nothing, so an old record at the old offset cannot count."""
    try:
        with open(path, 'rb') as stream:
            if isinstance(offset, tuple):
                info = os.fstat(stream.fileno())
                if (info.st_dev, info.st_ino) != offset[:2] or info.st_size < offset[2]:
                    return
                offset = offset[2]
            end = stream.seek(0, os.SEEK_END)
            if offset >= end:
                return
            stream.seek(max(0, offset - 1))
            at_line_start = not offset or stream.read(1) == b'\n'
            tail = BytesIO(stream.read(end - offset))
    except OSError:
        return
    if not at_line_start:
        tail.readline()
    for line in tail:
        if not any(marker in line for marker in markers):
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict) and record.get('sessionId', thread) == thread:
            yield record


def _claude_draft_prompt(path, thread, prompt_after):
    prompt = None
    for record in _claude_draft_records(path, thread, (b'"user"', b'"assistant"', b'"turn_duration"'),
                                        offset=prompt_after):
        kind = record.get('type')
        if ((kind == 'assistant' and not record.get('isSidechain'))
                or (kind == 'system' and record.get('subtype') == 'turn_duration')):
            prompt = None
        if kind != 'user' or record.get('isSidechain') or record.get('isMeta'):
            continue
        message = record.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, list):
            part = content[0] if len(content) == 1 else None
            content = part.get('text') if isinstance(part, dict) and part.get('type') == 'text' else None
        # Any other user record (a tool result, a command, an image prompt, an interrupt) ends the candidate:
        # an older prompt must never stand in for one Tether cannot read.
        typed = (isinstance(content, str) and not record.get('isCompactSummary') and 'toolUseResult' not in record
                 and record.get('turnOrigin') != 'scheduled'
                 and not content.startswith(('[Request interrupted', '<command-name>', '<local-command-',
                                             '<task-notification>', '<bash-input>', '<bash-stdout>', '<bash-stderr>')))
        prompt = content if typed else None
    return prompt


def _claude_draft_queue(path, thread, popped_after):
    return '\n'.join(
        record['content']
        for record in _claude_draft_records(path, thread, (b'"popAll"',), offset=popped_after)
        if record.get('type') == 'queue-operation' and record.get('operation') == 'popAll'
        and not record.get('isSidechain') and isinstance(record.get('content'), str)
    )


def _claude_draft_matches(text, rows):
    pos = blank_rows = 0
    for row in rows:
        if not row:
            blank_rows += 1
            continue
        end = CLAUDE_DRAFT_WHITESPACE.match(text, pos).end()
        newlines = text.count('\n', pos, end)
        if pos == 0:
            if newlines != blank_rows:
                return False
        else:
            min_newlines = blank_rows + 1 if blank_rows else 0
            if not min_newlines <= newlines <= blank_rows + 1:
                return False
        if not text.startswith(row, end):
            return False
        pos = end + len(row)
        blank_rows = 0
    return (CLAUDE_DRAFT_WHITESPACE.fullmatch(text, pos) is not None
            and text.count('\n', pos) == blank_rows)


def claude_draft_text(entry, rows, *, prompt_after=None, popped_after=None, sleep=None):
    """Match a wrapped draft against its action's records (claude_2.1.336_wrapped_draft).

    Claude writes the in-flight user prompt about 0.7 s after Enter. Stop uses a prompt
    recorded after Tether's Escape, which binds it to the stopped turn. An earlier
    record can come from a previous Stop. No reply or turn end may follow the prompt.
    Cancel queued uses the complete popAll text recorded after Tether's Up press.
    """
    if not rows:
        return ''
    if not any(rows):
        return None
    if len(rows) == 1:
        return rows[0]
    thread = entry.get('thread')
    path = entry.get('transcript')
    offset = prompt_after if popped_after is None else popped_after
    if offset is None or not path or not isinstance(thread, str) or not UUID.fullmatch(thread):
        return None
    read_text = _claude_draft_prompt if popped_after is None else _claude_draft_queue
    for attempt in range(6 if sleep is not None else 1):
        if attempt:
            sleep(.2)
        text = read_text(path, thread, offset)
        if text and _claude_draft_matches(text, rows):
            return text
    return None


ANSI_SGR = re.compile(r'\x1b\[[0-9;]*m')
AGY_MODE_HINT = detection_rules.pattern('antigravity', 'AGY_MODE_HINT')  # a narrow pane cuts the hint short
# Exact idle composer hints drawn in SGR 90 by agy 1.5.28 (fixtures/antigravity_1.5.28_hint/).
# Narrow panes keep the hint on one row and clip it with "...".
AGY_MODE_HINTS = (
    'Auto mode: edits & safe commands auto-approved (shift+tab to cycle)',
    'Accept-edits mode: file edits auto-approved (shift+tab to cycle)',
    'Plan mode: research & plan only (shift+tab to cycle)',
)


def _antigravity_mode_hints_for_width(width):
    """Exact single-row SGR-90 hints agy 1.5.28 draws inside a composer of `width` columns."""
    content = width - 3  # "> " on the left plus one cell on the right (70 -> 67 fits, 69 -> 66 clips, 15 -> 12).
    if content < 12:
        return ()
    return tuple(
        hint if len(hint) <= content else hint[:content - 3] + '...'
        for hint in AGY_MODE_HINTS
    )


def _is_antigravity_mode_hint(text, width):
    """True only when the whole box text equals an agy 1.5.28 mode hint for `width` columns."""
    if width is None or '\n' in text:
        return False
    return text in _antigravity_mode_hints_for_width(width)


def _normalise_hint_colour(colour):
    if isinstance(colour, int):
        return ('sgr', colour) if 90 <= colour <= 97 else ('256', colour)
    return colour


def placeholder_text(styled, marker, *, start=None, end=None, colour=None, allow_dim=True):
    """Input text only if every non-space character is faint (when allowed) or in the known hint colour.

    SGR state crosses rows. Extended colour parameters are data, not attributes:
    the 2 in 38;2;r;g;b does not mean faint, and a zero colour does not reset it.
    None means at least one character is typed text, or no input marker exists.
    """
    colour = _normalise_hint_colour(colour)
    rows, dim, foreground = [[]], False, None
    for part in re.split(r'(\x1b\[[0-9;]*m)', styled):
        if ANSI_SGR.fullmatch(part):
            codes = [int(code or 0) for code in part[2:-1].split(';')]
            at = 0
            while at < len(codes):
                code = codes[at]
                if code in (38, 48, 58) and at + 1 < len(codes):
                    count = 2 if codes[at + 1] == 5 else 4 if codes[at + 1] == 2 else 0
                    if code == 38:
                        foreground = ('256', codes[at + 2]) if count == 2 and at + 2 < len(codes) else None
                    at += count + 1
                    continue
                if code == 0:
                    dim, foreground = False, None
                elif code == 2:
                    dim = True
                elif code == 22:
                    dim = False
                elif 90 <= code <= 97:
                    foreground = ('sgr', code)
                elif code == 39 or 30 <= code <= 37:
                    foreground = None
                at += 1
        else:
            hint = (allow_dim and dim) or (colour is not None and foreground == colour)
            for index, line in enumerate(part.split('\n')):
                if index:
                    rows.append([])
                if line:
                    rows[-1].append((line, hint))
    if start is None:
        candidates = [i for i, row in enumerate(rows) if row and row[0][0][0] == marker]
        if not candidates:
            return None
        start = candidates[-1]
    result = []
    for i in range(start, end if end is not None else start + 1):
        row = rows[i]
        if i == start and row:
            first, hint = row[0]
            row = [(first[1:], hint), *row[1:]]
        if any(text.strip() and not hint for text, hint in row):
            return None
        result.append(''.join(text for text, _ in row).strip())
    return '\n'.join(result)


def _antigravity_placeholder_text(styled, marker='>', *, start=None, end=None, width=None):
    """Read an Antigravity hint: dim or 1.5.25 colour-109 text, or an exact 1.5.28 mode hint in SGR 90."""
    text = placeholder_text(styled, marker, start=start, end=end, colour=('256', 109))
    if text is not None:
        return text
    if marker != '>' or width is None:
        return None
    sgr90 = placeholder_text(styled, marker, start=start, end=end, colour=('sgr', 90), allow_dim=False)
    return sgr90 if sgr90 is not None and _is_antigravity_mode_hint(sgr90, width) else None


def hint_prompt_text(styled, marker):
    if marker != '>':
        return placeholder_text(styled, marker, colour=('256', 109)) or ''
    if any(separator in styled for separator in EXTRA_LINE_BREAKS):
        return ''
    lines = ANSI_SGR.sub('', styled).splitlines()
    box = antigravity_input_box(lines, busy_ok=True)
    if box is None:
        return ''
    start, end = box
    return _antigravity_placeholder_text(
        styled, marker, start=start, end=end, width=len(lines[start - 1].rstrip())
    ) or ''


def antigravity_hint_mode(styled):
    """The mode that agy's exact grey hint in the empty input box names, or ''. Default has no hint."""
    hint = hint_prompt_text(styled, '>')
    return next((mode for mode, start in (('auto', 'Auto mode: '), ('accept-edits', 'Accept-edits mode: '),
                                          ('plan', 'Plan mode: ')) if hint.startswith(start)), '')


def dim_prompt_text(styled):
    """Text of Claude's input line when every visible character is dimmed (a placeholder or suggested reply)."""
    return placeholder_text(styled, '❯') or ''


def suggestion(entry, run=subprocess.run, *, parse_screen=_parse_screen):
    """A reply Claude has prepared for the user, shown dimmed in the input box."""
    text = parse_screen(dim_prompt_text, capture(entry, run, styled=True))
    return '' if text == 'Press up to edit queued messages' or text.startswith('Try ') else text


AGY_PANEL = detection_rules.pattern('antigravity', 'AGY_PANEL')


def close_agy_panel(entry, run=subprocess.run):
    """Antigravity's /usage, /help ... open full-screen panels that swallow typing: close one (Esc) before sending anything."""
    if entry.get('agent') != 'antigravity':
        return
    for _ in range(3):
        screen = capture(entry, run)
        lines = screen.splitlines()
        if not AGY_PANEL.search(joined_lines(lines[-40:])):
            return
        # Panel hints quoted in chat history must not send Esc into a live draft
        # or a chooser. The real information panels replace the input box.
        # A numbered cursor row anywhere on screen may be an open menu: a tall one wraps above any fixed tail, and
        # its rows can look like chat. Refuse rather than guess; the send then fails with the panel still open.
        if approval(screen, agent='antigravity') or any(CURSOR_ITEM.match(line) for line in lines):
            return
        if any(line.startswith('>') and i and lines[i - 1].lstrip().startswith('─')
               and any(row.lstrip().startswith('─') for row in lines[i + 1:]) for i, line in enumerate(lines)):
            return
        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Escape'], check=True, capture_output=True, timeout=5)
        time.sleep(.5)
    if AGY_PANEL.search(joined_lines(capture(entry, run).splitlines()[-40:])):
        raise RuntimeError('An Antigravity panel is open. Close it in Termius, then send again.')


PANEL_CLOSE = detection_rules.pattern('claude', 'PANEL_CLOSE')


PARTIAL_PICKER_HINT = detection_rules.pattern('common', 'PARTIAL_PICKER_HINT')


def close_info_panel(entry, run=subprocess.run):
    """A read-only panel such as /usage, /status or /cost covers Claude's input box. Sending a message means the person
    is done with it, so press Esc once. A menu, picker or approval asks something, so it is never closed here."""
    if entry.get('agent') != 'claude':
        return False
    screen = capture(entry, run)
    lines = screen.rstrip().splitlines()
    footer = joined_lines(lines[-8:])
    panel = PANEL_CLOSE.search(footer) or any(SETTINGS_TABS.match(line) for line in lines)
    partial_picker = PARTIAL_PICKER_HINT.search(footer) and any(PICKER_CURSOR.match(line) for line in lines[-30:])
    # A numbered cursor row anywhere on screen may be an open menu (see close_agy_panel): never press Esc into it.
    if (approval(screen, agent=entry.get('agent')) or cursor_picker(screen, rows_below=True) or partial_picker or not panel
            or any(CURSOR_ITEM.match(line) for line in lines)):
        return False
    run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Escape'], check=True, capture_output=True, timeout=5)
    time.sleep(.4)
    return True


_escape_seen = {}


def _escape_identity(entry):
    return entry['id'], entry.get('thread'), entry.get('owner_pid'), entry.get('process_start')


def escape_sent(entry, now=None):
    """Start the duplicate window only after Escape was sent."""
    _escape_seen[_escape_identity(entry)] = time.monotonic() if now is None else now


def drop_double_escape(entry, run=subprocess.run, now=None):
    """Suppress repeated Esc requests only at Claude's visible, empty input box."""
    if entry.get('agent') != 'claude':
        return False
    now = time.monotonic() if now is None else now
    previous = _escape_seen.get(_escape_identity(entry))
    if previous is None or not 0 <= now - previous < 1.0:
        return False
    try:
        return not any(prompt_draft(entry, run))
    except RuntimeError:
        return False  # a picker, approval or hidden input box must still receive Esc


KEPT_STOP = ('Draft kept in Claude. Stopped; Tether could not tell where the draft’s lines break, '
             'so it stays in Claude’s input box. Open the tab in Terminals to edit or send it.')
KEPT_UNQUEUE = ('Draft kept in Claude. The queued text is back in Claude’s input box; '
                'Tether could not tell where its lines break. Open the tab in Terminals to edit or send it.')


def _draft_kept_message(entry, message):
    if version := _agent_version(entry):
        message += f' Tether checks this against Claude’s transcript; Claude {version} may have changed it.'
    return message


def stop_antigravity(entry, run=subprocess.run, *, turn=None):
    """Interrupt Antigravity only while the terminal shows a working turn."""
    if entry.get('agent') != 'antigravity':
        raise ValueError('Antigravity Stop requires an Antigravity session.')
    if entry.get('agent_channel') == 'acp':
        import agy_acp
        try:
            return agy_acp.stop_turn(entry, turn=turn, run=run)
        except agy_acp.HostStale as exc:
            raise AcpScreenWriteRefused(str(exc)) from exc
    verify(entry, run)
    screen = capture(entry, run, join_wrapped=True)
    # B1415 r3 #4: the raw routes' classifier runs first. A numbered question inside a working composer, or agy's
    # report of a pending tool confirmation, shows an approval; the working spinner does not make Escape safe there.
    if question := agy_question_refusal(entry, prompt_actions.plain(screen)):
        raise AntigravityStopRefused(None, entry, question=question) from question
    working = antigravity_stop_state(screen)
    if working is not True:
        raise AntigravityStopRefused(working, entry, prompt_actions.plain(screen))
    run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Escape'],
        check=True, capture_output=True, timeout=5)
    return {}


def _require_claude_turn(entry, frame, run):
    """Refuse unless this frame shows a running turn that Escape can interrupt."""
    # A ✦ card can stay on screen while Claude works; Escape still interrupts the turn there.
    kind, _ = screen_key_prompt(entry, frame, run)
    frame = claude_stop_frame(frame)
    if kind or not (claude_screen_working(prompt_actions.plain(frame), frame) or claude_replying(entry, frame, run)):
        raise ScreenPromptChanged(entry)


def _leave_claude_footer(entry, run, sleep, *, pressed):
    """Escape out of the tasks pill or the agent bar, and return once a new frame shows the turn still running with
    the keys back in the input box. pressed: an Escape went out just now, so only wait for its redraw."""
    if not pressed:
        verify(entry, run)  # the waits before this take seconds; the pane can run another conversation by now
        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Escape'], check=True, capture_output=True, timeout=5)
    for _ in range(20):  # a loaded server took 1.8 s to redraw
        sleep(.2)
        frame = capture(entry, run, styled=True)
        if not claude_footer_focus(frame):
            return _require_claude_turn(entry, frame, run)
    raise ScreenPromptChanged(entry)


def _leave_agent_view(entry, frame, run, sleep):
    """Go from a background agent's own chat back to the main chat and return its frame, with "main" still selected in
    the agent bar. The agent keeps running: Escape would stop it, so select "main" with Down or Up, then press Enter
    (B1704, checked on Claude Code 2.1.358). Each key needs a new frame that shows what the last key did."""
    registry, unreadable = claude_registry_read(entry)
    if unreadable or registry.get('sessionId') != entry.get('thread') or not claude_hooks.claude_busy(entry, registry):
        raise ScreenPromptChanged(entry)  # no main turn to stop, so leave the terminal as it is
    focus = _agent_view_focus(frame)
    for _ in range(12):  # Claude shows at most 6 bar rows and the pill
        if focus is None or screen_key_prompt(entry, frame, run)[0]:
            break
        place, rows = focus
        key, expected = (('Down', ('pill', 0)) if place == 'box' else ('Down', (0,)) if place == 'pill'
                         else ('Up', (place - 1,)) if place else ('Enter', ()))
        verify(entry, run)
        run([paths.TMUX, 'send-keys', '-t', entry['id'], key], check=True, capture_output=True, timeout=5)
        for _ in range(20):
            sleep(.2)
            frame = capture(entry, run, styled=True)
            if key == 'Enter':
                if (claude_footer_focus(frame) == 'row'
                        and any(text == '❯ ● main' for _, text in _claude_footer_rows(frame))):
                    return frame
            elif (now := _agent_view_focus(frame)) != focus:
                break
        else:
            break
        # Another row count means that an agent started or ended, so the selection can have moved without this key.
        if now is None or now[1] != rows or now[0] not in expected:
            break
        focus = now
    raise ScreenPromptChanged(entry)


def stop_turn(entry, run=subprocess.run, sleep=time.sleep, *, require_working=False):
    """Interrupt Claude and return text it restores into a previously empty input."""
    if entry.get('agent') != 'claude':
        raise ValueError('Only Claude turns can be stopped with draft restoration.')
    verify(entry, run)
    try:
        before = [line for line in prompt_draft(entry, run) if line]
    except RuntimeError:
        before = None
    with ask_bridge.screen_reply(entry):
        duplicate = drop_double_escape(entry, run)
        prompt_after = _claude_transcript_mark(entry)
        if require_working:
            frame = capture(entry, run, styled=True)
            focus = claude_footer_focus(frame)
            if focus == 'agent view':
                if duplicate:  # an Escape went out just now, so this frame may not show what has the keys
                    raise ScreenPromptChanged(entry)
                frame = _leave_agent_view(entry, frame, run, sleep)
            _require_claude_turn(entry, frame, run)
            if focus:  # after the agent view, "main" is still selected in the agent bar
                _leave_claude_footer(entry, run, sleep, pressed=duplicate)
                duplicate = False
                verify(entry, run)  # the waits take seconds; the pane can run another conversation by now
                try:  # a selected "❯ ● main" row reads as the input box, so read the draft again
                    before = [line for line in prompt_draft(entry, run) if line]
                except RuntimeError:
                    before = None
        if duplicate:
            return {'restored': ''}
        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Escape'],
            check=True, capture_output=True, timeout=5)
        escape_sent(entry)
    if before != []:
        return {'restored': ''}
    unverified = False
    # A message that is sent before Claude restores the prompt lands behind it (B1739). Under load Claude can
    # handle Escape late, and draws the prompt up to 0.8 s after its spinner is gone (measured on 2.1.358).
    # So wait while the screen works, and give up after 8 idle reads in a row. The caller holds SEND_LOCK.
    idle = 0
    for _ in range(25):
        sleep(.2)
        try:
            draft = prompt_draft(entry, run, verified_box=True)
            if any(draft):
                sleep(.2)
                draft = prompt_draft(entry, run, verified_box=True)
        except RuntimeError as exc:
            # A later redraw must not hide an unverified draft seen earlier: only a verified read clears this.
            unverified = unverified or isinstance(exc, UnverifiedBox)
            idle = 0  # a hidden box is a redraw, not an idle read
            continue  # Claude may temporarily hide its input while it redraws.
        unverified = False
        if any(draft):
            text = claude_draft_text(entry, draft, prompt_after=prompt_after, sleep=sleep)
            try:
                if text is None:
                    raise DraftChanged
                clear_draft(entry, run, expect=draft)
            except DraftChanged:
                return {'restored': '', 'kept': _draft_kept_message(entry, KEPT_STOP)}
            return {'restored': text}
        idle = idle + 1 if claude_screen_working(capture(entry, run)) is False else 0
        if idle >= 8:
            break
    if unverified:
        return {'restored': '', 'kept': _draft_kept_message(entry, KEPT_STOP)}
    return {'restored': ''}


def _refuse_draft(draft):
    if draft_present(draft):
        raise DraftError('There is an unsent draft in the agent input. Clear it, then send again.')
    return draft


_CODEX_PLACEHOLDER = re.compile('Ask.Codex.to.do.anything')  # A leftover character can stand in a blank cell.


def empty_prompt(entry, run=subprocess.run, *, read_only=False, busy_ok=False):
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        if read_only:
            return []
        _refuse_acp_screen_write(entry)
    if not read_only:
        close_agy_panel(entry, run)
    try:
        draft = prompt_draft(entry, run, read_only=read_only, **({'busy_ok': True} if busy_ok else {}))
    except PaneTooSmall:
        raise
    except RuntimeError as exc:
        if read_only or 'input box' not in str(exc) or not close_info_panel(entry, run):
            raise
        draft = prompt_draft(entry, run, **({'busy_ok': True} if busy_ok else {}))
    if (not read_only and entry['agent'] == 'codex' and _CODEX_PLACEHOLDER.search('\n'.join(draft))
            and codex_cells.repaint(entry['id'], run)):
        # Codex shows its placeholder only in an empty box, so the other text can be a leftover of tmux 3.4 (B1812).
        draft = prompt_draft(entry, run)
    return _refuse_draft(draft)


def draft_present(draft):
    """True when the input holds a draft: text, or Codex blank rows only (B1323), which a paste would join."""
    return any(draft) or getattr(draft, 'blank_rows', False)


def login_code_draft(screen):
    prompts = list(re.finditer(r'Paste\s+code\s+here\s+if\s+prompted\s*>', screen, re.I))
    return re.split(r'\bEsc\s+to\s+cancel\b', screen[prompts[-1].end():], maxsplit=1, flags=re.I)[0].strip() if prompts else None


class AntigravityTypedNoEnter(ScreenPromptChanged):
    def __init__(self, reason):
        RuntimeError.__init__(self, f'Tether typed the text and did not press Enter. {reason}')


def _agy_composer_rows(styled, screen):
    """The rows of agy's composer frame after its 2-column prompt, trailing spaces cut, the frame's width (None when no
    rule row shows it), and whether agy's own grey '↑ N more lines' is the first row. The rows are [] when the frame
    shows agy's placeholder hint; the result is None when the screen shows no composer that takes input."""
    rows = [row.rstrip() for row in screen.splitlines()]
    if not (box := antigravity_input_box(rows, busy_ok=True)):
        return None
    start, end = box
    rule = rows[start - 1] if start else ''
    width = len(rule) if re.fullmatch(r'─{3,}', rule) else None
    if _antigravity_placeholder_text(styled, rows[start][0], start=start, end=end, width=width) is not None:
        return [], width, False
    found = [row[2:] for row in rows[start:end]]
    drawn = styled.splitlines()[start]
    capped = bool((more := AGY_COUNT_ROW.fullmatch(found[0])) and more[1] == '↑'
                  and re.search('\x1b\\[90m' + re.escape(more[0]) + r'(?:\x1b\[39m)? *$', drawn))
    return found, width, capped


def _agy_composer_text(styled, screen):
    """The text in agy's composer frame with all white space removed, '' when the frame shows agy's placeholder hint,
    or None when the screen shows no composer that takes input. Use it only to tell an empty draft from text;
    agy_draft_is compares a draft with typed text."""
    if (found := _agy_composer_rows(styled, screen)) is None:
        return None
    return re.sub(r'\s', '', ''.join(found[0]))


def _agy_cells(char):
    if unicodedata.category(char) in ('Mn', 'Me', 'Cf'):
        return 0
    return 2 if unicodedata.east_asian_width(char) in 'WF' else 1


def _agy_wrapped(line, usable):
    """The rows agy draws for one line of a draft, trailing spaces cut. B1226: about 3400 random pastes into agy 1.6.3 at
    36, 50 and 120 columns, with CJK and emoji, gave this rule. A word goes to the next row with the space after it when
    both do not fit, and only a word longer than a row breaks inside."""
    rows, filled = [''], 0
    word, cells = '', 0

    def place(new_row):
        nonlocal filled, word, cells
        if new_row:
            rows.append('')
            filled = 0
        rows[-1] += word
        filled, word, cells = filled + cells, '', 0

    for char in line:
        size = _agy_cells(char)
        if cells + size > usable and not char.isspace():
            place(bool(rows[-1]))  # a wide character does not fit on the last column of its word's row
        word, cells = word + char, cells + size
        if char.isspace():
            place(filled + cells > usable)
        elif size and cells >= usable:
            place(bool(rows[-1]))
    place(filled + cells > usable)
    return [row.rstrip() for row in rows]


# agy folds a long paste into this one row: from 11 lines (1.5.25) or 16 lines (1.6.3), or about 1000 characters.
AGY_FOLDED = re.compile(r'\[Pasted text #[1-9]\d*(?: \+(\d+) lines| (\d+) chars)\]')
AGY_FOLD_LINES = 11
AGY_FOLD_CHARS = 1000


def _agy_hidden(char):
    """True for the joiners and variation selectors that tmux leaves out of a capture."""
    return unicodedata.category(char) == 'Cf' or '\ufe00' <= char <= '\ufe0f'


def _agy_row_is(row, want):
    """Compare one drawn row with the row of the text. agy and tmux count some emoji and marks differently, and the
    screen then has 2 or 4 more spaces right after that character. Nothing else can differ."""
    ends = {0}  # every place in the row where the part of `want` read so far can end; a regex here can take hours
    for at, char in enumerate(want):
        ends = {end + 1 for end in ends if row.startswith(char, end)} | (ends if _agy_hidden(char) else set())
        if (_agy_hidden(char) or unicodedata.category(char) in ('Mn', 'Me', 'Mc')
                or '\U0001f3fb' <= char <= '\U0001f3ff' or at and want[at - 1] == '\u200d') \
                and not (at + 1 < len(want) and _agy_hidden(want[at + 1])):
            ends |= {end + more for end in ends for more in (2, 4) if row.startswith(' ' * more, end)}
        if not ends:
            return False
    return len(row) in ends


def agy_draft_is(rows, width, text, *, capped=False):
    """True only when agy's composer rows show exactly `text` as agy draws it (B1415 r4 replay, B1226). `rows`, `width`
    and `capped` come from _agy_composer_rows. agy removes the line breaks at the end of a paste and draws a tab as four
    spaces and a Unicode line separator as one. Spaces at a row's end cannot show, because tmux trims them.
    - A long draft shows only its end, under '↑ N more lines': the rows shown and the number must both fit.
    - A folded paste shows only its size, so only the size can be compared."""
    lines = re.sub('[\u2028\u2029]', ' ', text.rstrip('\n').replace('\t', '    ')).split('\n')
    if not rows or all(char.isspace() or _agy_hidden(char) for char in text):
        return False
    if len(rows) == 1 and (fold := AGY_FOLDED.fullmatch(rows[0])):
        if fold[1] and len(lines) >= AGY_FOLD_LINES:
            return int(fold[1]) == len(lines)
        if fold[2] and len(text) >= AGY_FOLD_CHARS:
            return int(fold[2]) == len(text)
    if width is None:
        return len(lines) == len(rows) == 1 and rows[0] == lines[0].rstrip()
    if width < 5:
        return False
    want = [row for line in lines for row in _agy_wrapped(line, width - 3)]
    if capped:
        hidden = int(re.search(r'\d+', rows[0])[0])
        rows = rows[1:]
        if not rows or hidden < 1 or hidden + len(rows) != len(want):
            return False
        want = want[hidden:]
    elif len(rows) == len(want) + 1 and not rows[-1] and sum(map(_agy_cells, want[-1])) >= width - 3:
        rows = rows[:-1]  # a last word that fills its row leaves a blank row for the cursor
    return len(rows) == len(want) and all(map(_agy_row_is, rows, want))


def antigravity_type_enter_text(text):
    """B1415 r3 #1, #2: refuse /type text that Tether cannot check on screen before Enter, before it types."""
    if not text.strip():
        raise DraftError('Antigravity takes no reply of only spaces, so Tether typed nothing.')
    if text.lstrip().startswith('/') and not text.startswith('/'):
        raise DraftError(AGY_LEADING_SPACE)
    if text.startswith('/') and not antigravity_command_checkable(text):
        raise DraftError(AGY_UNCHECKABLE)


def antigravity_typed(entry, text, run=subprocess.run, sleep=time.sleep):
    _refuse_acp_screen_write(entry)
    """B1415 r2 #2, r3 #1, #2: the check right before Enter after /type typed text on an agy pane. The draft was
    empty before Tether typed (require_antigravity_type_screen). A chooser can open between that check and Enter,
    and Enter then answers whichever row its cursor is on; Enter on a slash menu runs its highlighted row. So one
    capture must show no question (agy_question_refusal) and, for slash text, the command alone in the composer with
    its own row highlighted (antigravity_command_screen_ready, as /send checks it); for other text, the composer with
    no menu under it and exactly the typed text in it. Enter follows that capture at once. agy draws typed text a
    moment later, so this reads again for up to a second. Anything else raises, and no Enter is sent."""
    for _ in range(20):
        styled = capture(entry, run, styled=True)
        screen = prompt_actions.plain(styled)
        if refusal := agy_question_refusal(entry, screen):
            raise AntigravityTypedNoEnter(str(refusal)) from refusal
        lines = screen.splitlines()
        if text.startswith('/'):
            if antigravity_command_screen_ready(lines, text):
                return
        elif _antigravity_composer([line.rstrip() for line in lines]) and (found := _agy_composer_rows(styled, screen)) \
                and agy_draft_is(*found[:2], text, capped=found[2]):
            return
        sleep(.05)
    if text.startswith('/'):
        raise AntigravityTypedNoEnter('Antigravity does not show this command alone in its input box with its own '
                                      'row highlighted in the command menu, so Enter could run another command. '
                                      'Check the terminal.' + agy_screen_note(entry, screen))
    raise AntigravityTypedNoEnter('Antigravity does not show exactly the typed text in its input box. Check the '
                                  'terminal.' + agy_screen_note(entry, screen))


def type_text(entry, text, enter=False, run=subprocess.run, login_url=None, sleep=time.sleep, *, screen_prompt=None):
    _refuse_acp_screen_write(entry)
    if not isinstance(text, str) or not 0 < len(text) <= 500 or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError('Enter up to 500 characters of text.')
    if login_url is None:
        if entry['agent'] == 'claude':
            raise ScreenPromptChanged(entry)  # Unbound text on a Claude screen can answer a prompt (B695).
        verify(entry, run)
        if entry['agent'] == 'antigravity':
            if enter:
                antigravity_type_enter_text(text)
            require_antigravity_type_screen(entry, run, enter=enter)
        if entry['agent'] == 'codex':
            shot = capture_with_width(entry, run)
            if trust_screen(entry, shot[0]):
                refuse_trust_screen(entry, run)
            if codex_card_read(entry, run, [], shot=shot)[1]:  # "s" and Enter on an effort list chooses it (B1337)
                raise MenuChanged(CODEX_CARD_KEYS)
            codex_screen_check(entry, screen_prompt, shot)
        run([paths.TMUX, 'send-keys', '-t', entry['id'], '-l', '--', text], check=True, capture_output=True, timeout=5)
        if enter:
            if entry['agent'] == 'antigravity':
                antigravity_typed(entry, text, run, sleep)  # B1415 r2 #2: the last capture before Enter
            elif entry['agent'] == 'codex':
                # A key in the text can answer a menu at once, and Codex draws a draft in forms that no check here
                # reads, so no Enter is safe to send after typed text (B1334).
                raise MenuChanged(CODEX_TYPED_NO_ENTER)
            run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Enter'], check=True, capture_output=True, timeout=5)
        return
    verify(entry, run)
    if entry['agent'] != 'claude':
        raise RuntimeError('The sign-in prompt changed. Reload and try again.')
    with ask_bridge.screen_reply(entry):
        screen = capture(entry, run)
        if login_code_draft(screen):
            raise DraftError('The sign-in field has text. Check the terminal before sending.')
        screen = login_capture(entry, screen, run)
        link = login_link(screen.splitlines(), 'claude')
        if not link or not link['code'] or link['url'] != login_url:
            raise ScreenPromptChanged(entry)
        if login_code_draft(screen):
            raise DraftError('The sign-in field has text. Check the terminal before sending.')
        if login_code_draft(screen) != '':
            raise DraftError('The sign-in field has text or is not visible. Check the terminal before sending.')
        # tmux handles a trailing semicolon as a command separator unless escaped.
        literal = text[:-1] + r'\;' if text.endswith(';') else text
        command = [paths.TMUX, 'send-keys', '-t', entry['id'], '-l', '--', literal]
        if enter:
            command += [';', 'send-keys', '-t', entry['id'], 'Enter']
        run(command, check=True, capture_output=True, timeout=5)


def card_key(entry, key, run=subprocess.run, sleep=time.sleep, *, screen_prompt=None):
    """Press one key of a ✦ card. Claude takes a card's hotkeys only while the card holds the keyboard. It moves the focus
    there by itself only when Claude is idle and the input box is empty; otherwise the digit is typed into the box, which then
    blocks every later send. So: refuse when the box has text. If the digit lands as text, remove it, focus the card with
    Ctrl+X Tab (Claude's abovePrompt:focus key) and press it once more. If it lands as text again, remove it and give up."""
    verify(entry, run)
    if screen_prompt is not None:
        verify_screen_key(entry, screen_prompt, key, run, heads_up=True)

    def read_draft():
        try:
            return [line for line in prompt_draft(entry, run) if line]
        except RuntimeError:
            if screen_prompt is not None:
                verify_screen_key(entry, screen_prompt, key, run, heads_up=True)
            raise

    draft = read_draft()
    if draft:
        raise DraftError(f'Claude’s input box has text (“{" ".join(draft)[:40]}”). Clear it, then tap again.')
    def press(*keys):
        with ask_bridge.screen_reply(entry):
            if screen_prompt is not None:
                verify(entry, run)
                verify_screen_key(entry, screen_prompt, key, run, heads_up=True)
            run([paths.TMUX, 'send-keys', '-t', entry['id'], *keys], check=True, capture_output=True, timeout=5)

    def typed():
        return read_draft() == [key]
    press(key)
    sleep(.3)
    if not typed():
        return
    press('BSpace')
    press('C-x', 'Tab')
    sleep(.2)
    press(key)
    sleep(.3)
    if typed():
        press('BSpace')
        raise RuntimeError('Claude did not take the key, so the card is not active now. Open the terminal to answer it.')


class DraftChanged(DraftError):
    """The input box no longer holds the rows that were checked, so clearing it could erase someone's edit."""


def clear_draft(entry, run=subprocess.run, *, expect=None, raw_codex=False, before_clear=None, input_token=None):
    """Clear the agent input if it still matches `expect`. Call `before_clear` after the check, before any key."""
    _refuse_acp_screen_write(entry)
    verify(entry, run)
    # The chat's Clear button, on request: live probes verified these keys in agy's busy composer (B1038).
    busy_ok = entry['agent'] == 'antigravity'
    if input_token is not None:
        current = input_draft(entry, run, strict=True)
        if current is None or current['token'] != input_token or not current['complete']:
            raise DraftChanged
        draft = current['rows']
    else:
        try:
            draft = prompt_draft(entry, run, verified_box=expect is not None, raw_codex=raw_codex, busy_ok=busy_ok)
        except RuntimeError as exc:
            if expect is None:
                raise
            raise DraftChanged from exc
        if expect is not None and (draft != expect or not getattr(draft, 'complete', True)):
            raise DraftChanged
    if not draft_present(draft):
        return
    keys = lambda *k: run([paths.TMUX, 'send-keys', '-t', entry['id'], *k], check=True, capture_output=True, timeout=5)
    if before_clear is not None:
        before_clear()
    keys('C-e')
    # Ctrl+U clears to the start of the line; Backspace joins the previous line of a multi-line draft.
    def still_has_draft():
        if input_token is None:
            return draft_present(prompt_draft(entry, run, busy_ok=busy_ok))
        current = prompt_draft(_input_draft_entry(entry), run, _size_retry=False, _known_box=True)
        if not _input_draft_complete(entry['agent'], current):
            raise DraftError('Could not verify the remaining draft. Check the terminal.')
        return draft_present(current)

    for _ in range(40):
        keys('C-u')
        time.sleep(.05)
        if not still_has_draft():
            return
        keys('BSpace')
        if not still_has_draft():
            return
    raise DraftError('Could not clear the draft. Clear it in Termius.')


def clear_own_agy_draft(entry, is_own, run=subprocess.run):
    """Empty agy's input box when is_own(rows, width) proves that Tether typed all of it (B1688). Return True when it did
    and False, with no key sent, when the box is empty or holds anything else.
    Ctrl+E and Ctrl+U clear a draft without line breaks, also a wrapped one (checked live, agy 1.6.4). They go once: a
    draft that is still there may hold someone's text now, so no more keys follow (B1140)."""
    _refuse_acp_screen_write(entry)

    def read(**options):
        verify(entry, run, **options)
        styled = capture(entry, run, styled=True, join_wrapped=True)
        return styled, ANSI_SGR.sub('', styled)

    styled, screen = read(leave_copy_mode=True)  # as submit does for every message
    found = _agy_composer_rows(styled, screen)
    frame = _antigravity_composer([row.rstrip() for row in screen.splitlines()])
    if not (found and frame and not found[2] and not approval(screen, agent='antigravity')
            and _agy_prompt_footer(frame[2]) and is_own(*found[:2])):
        return False
    run([paths.TMUX, 'send-keys', '-t', entry['id'], 'C-e', 'C-u'], check=True, capture_output=True, timeout=5)
    deadline = time.monotonic() + AGY_COMMAND_BUDGET
    while _agy_composer_text(*read()) != '':
        if time.monotonic() >= deadline:
            raise DraftError('Tether could not clear its own unsent text in the Antigravity input box.')
        time.sleep(.05)
    return True


def clear_own_claude_draft(entry, is_own, run=subprocess.run):
    """Empty Claude's input box when is_own(rows) proves that Tether wrote all of it (B1049). Return True when it did
    and False, with no key sent, when the box is empty, cannot be read in full or holds anything else.
    Ctrl+K and Ctrl+U take a character run or a line break each, so two of both for each row clear the box from any cursor
    position (checked live, Claude 2.1.358). They go once: text that is still there may be someone's (B1140).
    Nobody may have typed since the first read. Ctrl+S then brings back a draft that the lost request had stashed, so the
    caller sees it. Without a stash it does nothing."""
    typed_since = int(time.time())  # whole seconds, as in submit

    def read(present=None):
        """Read the box, for up to a second until it holds text or not. None: no box that Tether can verify."""
        deadline = time.monotonic() + 1
        while True:
            try:
                draft = prompt_draft(entry, run, verified_box=True)
            except UnverifiedBox:
                draft = None
            if present is None or draft is not None and any(draft) == present or time.monotonic() >= deadline:
                return draft
            time.sleep(.05)

    def press(*keys):
        try:
            typed = _typed_in_pane(entry, run, typed_since)
        except DraftUnverified as exc:
            raise RuntimeError("Could not check who typed in Claude's input box.") from exc
        if typed:
            raise DraftError("Someone is typing in Claude's tab. Tether did not clear its own unsent text.")
        verify(entry, run)
        run([paths.TMUX, 'send-keys', '-t', entry['id'], *keys], check=True, capture_output=True, timeout=5)

    try:
        verify(entry, run, leave_copy_mode=True)  # as submit does for every message
        draft = read()
        if not (draft and any(draft) and getattr(draft, 'complete', True) and is_own(draft)):
            return False
        press(*['C-k'] * 2 * len(draft), *['C-u'] * 2 * len(draft))
        left = read(present=False)
        if left is None or any(left):
            raise DraftError("Tether could not clear its own unsent text in Claude's input box.")
        press('C-s')
        read(present=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not check Claude's input box for an unsent request.") from exc
    return True


QUEUE_HINT = 'Press up to edit queued messages'


class DraftKept(RuntimeError):
    pass


def unqueue(entry, run=subprocess.run, sleep=time.sleep, *, _size_retry=True):
    """Take back what waits in Claude's queue: Up pulls every queued message into its input (Claude's own "edit queued"),
    then the input is cleared if the text can be restored to the page's message box."""
    if entry.get('agent') != 'claude':
        raise ValueError('Only Claude queues can be cancelled from here.')
    verify(entry, run)
    styled = capture(entry, run, styled=True)
    lines = ANSI_SGR.sub('', styled).splitlines()
    prompts = [line for line in lines if line.startswith('❯')]
    if not prompts:
        if not _size_retry:
            raise PaneTooSmall(SIZE_HELP)
        reason = small_pane_reason(entry, run)
        if reason:
            window_size.apply(run)
            sleep(.1)
            return unqueue(entry, run, sleep, _size_retry=False)
    _refuse_claude_question(entry, styled)
    if not prompts or QUEUE_HINT not in prompts[-1]:
        raise RuntimeError('Nothing is queued. Claude may already have taken the message.')
    if ANSI_SGR.search(styled) and placeholder_text(styled, '❯') != prompts[-1][1:].strip():
        raise DraftError('There is an unsent draft in the agent input. Clear it, then send again.')
    popped_after = _claude_transcript_mark(entry)
    run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Up'], check=True, capture_output=True, timeout=5)
    unverified, error = False, None
    for _ in range(10):
        sleep(.15)
        try:
            draft = prompt_draft(entry, run, verified_box=True)
        except RuntimeError as exc:
            # Claude may still be redrawing. Only a verified read clears an unverified draft seen earlier.
            unverified, error = unverified or isinstance(exc, UnverifiedBox), exc
            continue
        unverified, error = False, None
        if any(draft):
            break
    else:
        if unverified:
            raise DraftKept(_draft_kept_message(entry, KEPT_UNQUEUE))
        if error is not None:
            raise error
        raise RuntimeError('Claude did not hand back the queued message. Check the terminal.')
    text = claude_draft_text(entry, draft, popped_after=popped_after, sleep=sleep)
    try:
        if text is None:
            raise DraftChanged
        clear_draft(entry, run, expect=draft)
    except DraftChanged:
        raise DraftKept(_draft_kept_message(entry, KEPT_UNQUEUE)) from None
    return text


class DeliveryUnknown(UnconfirmedDelivery):
    def __init__(self, evidence):
        super().__init__('Delivery unknown. Check the Antigravity terminal before sending again.')
        self.evidence = evidence


def _antigravity_queue_matches(row, message):
    preview = row.removeprefix('▸ ').removesuffix(AGY_QUEUE_HINT)
    shown = ' '.join(preview.split())
    lines = message.replace('\t', '    ').strip().splitlines()
    if not lines:
        return False
    first = ' '.join(lines[0].split())
    if shown == first:
        return True
    if shown.endswith('...'):
        prefix = shown[:-3].rstrip()
        return bool(prefix and first.startswith(prefix) and (len(first) > len(prefix) or len(lines) > 1))
    return False


def _antigravity_queue_advanced(before, after, clipped):
    if clipped and before == after:
        return False  # Identical visible rows cannot show whether the queue moved.
    previous = before[1:] if clipped else before
    if len(after) != len(previous) + 1 or after[:-2] != previous[:-1]:
        return False
    if not previous:
        return True
    # On narrow panes the old last row widens when the send hint moves to the new last row.
    old_last = previous[-1].removesuffix(AGY_QUEUE_HINT)
    widened = after[-2]
    return (widened == old_last
            or old_last.endswith('...') and widened.startswith(old_last[:-3]) and len(widened) > len(old_last) - 3)


def _antigravity_history_mark(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if stat.S_ISREG(info.st_mode):
                if info.st_size:
                    stream.seek(info.st_size - 1)
                at_line_start = not info.st_size or stream.read(1) == b'\n'
                return info.st_dev, info.st_ino, info.st_size, at_line_start
    except OSError:
        pass
    return None


def _antigravity_history_matches(path, mark, thread, key):
    from history import records

    if mark is None or not thread:
        return False
    dev, inode, offset, at_line_start = mark
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb', buffering=0) as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (dev, inode)
                    or info.st_size <= offset):
                return False
            stream.seek(offset)
            tail = BytesIO(stream.read(min(1024 * 1024, info.st_size - offset)))
        if not at_line_start:
            tail.readline()  # The first line started before Enter.
        for _, record, complete, _ in records(tail, tail.tell()):
            if (complete and isinstance(record, dict) and record.get('conversationId') == thread
                    and isinstance(display := record.get('display'), str) and antigravity.attempt_key(display) == key):
                current = path.stat()
                return (current.st_dev, current.st_ino) == (dev, inode) and current.st_size >= offset + tail.tell()
    except (OSError, RecursionError):
        pass
    return False


def _agy_prompt_footer(footer):
    """The footer under a composer that holds a plain message (B1226): agy's busy or queue hint or none, then a status
    from the closed list or none. A new model or mode refuses, and the error names the version."""
    hint = next((hint for hint in (AGY_BUSY_HINT, *AGY_QUEUE_FOOTERS) if footer.startswith(hint)), '')
    status = footer[len(hint):]
    return not status or status.startswith('  ') and _antigravity_known_status(status.strip())


# A final word with @ opens agy's file list, and Enter then picks a file and sends nothing. A space after it does not.
AGY_FINAL_MENTION = re.compile(r'(?:^|\s)@\S*\s*$')


def agy_paste_text(message):
    return message.rstrip() + ' ' if AGY_FINAL_MENTION.search(message) else message


def _agy_prompt_screen(entry, run, message):
    """The plain rows and the composer bounds of a screen that shows exactly this message and nothing that could take
    the Enter (B1226). A loaded host can draw the paste late, so read again for AGY_COMMAND_BUDGET, then refuse."""
    deadline = time.monotonic() + AGY_COMMAND_BUDGET
    while True:
        verify(entry, run)
        styled = capture(entry, run, styled=True, join_wrapped=True)
        screen = ANSI_SGR.sub('', styled)
        if approval(screen, agent='antigravity'):
            raise RuntimeError('An approval appeared during delivery. Check Termius before retrying.')
        rows = [row.rstrip() for row in screen.splitlines()]
        found = _agy_composer_rows(styled, screen)
        frame = _antigravity_composer(rows)
        known = bool(found and frame and _agy_prompt_footer(frame[2]))
        if known and agy_draft_is(*found[:2], agy_paste_text(message), capped=found[2]):
            return rows, frame[:2]
        if time.monotonic() >= deadline:
            break
        time.sleep(.05)
    if not known:
        raise RuntimeError(agy_unverified_box(entry))
    if (sends := _pointer_sends.get()) is not None:
        sends.add(('unsent', entry['id'], message))
    raise RuntimeError(('The Antigravity input box does not show exactly this message, so Tether did not press Enter. '
                        'Someone may have typed in it.' if any(found[0]) else
                        'The message did not appear in the Antigravity input box, so Tether did not press Enter.')
                       + ('' if _agent_version(entry) == AGY_CHECKED_VERSION else agy_screen_changed(entry)))


def antigravity_submit(entry, message, run, *, idle_only=False):
    """Send Enter once and look for a native user step or a matching new queue row."""
    _refuse_acp_screen_write(entry)
    time.sleep(.2)  # Let the bracketed paste finish before Enter.
    verify(entry, run)
    pid = entry['owner_pid']
    thread = entry['thread']
    pending = entry.get('pending_conversation')
    root = Path(entry.get('agy_root') or paths.ANTIGRAVITY)
    live = antigravity.live_entry([pid], root=root)  # Only the process's own presence lock can prove a bound thread.
    same_process = live.get('process_start') == entry['process_start']
    if same_process and not live.get('pending_conversation') and live['thread'] != thread:
        raise ConversationChanged('The Antigravity conversation changed. Reload its tab.')
    stamp, after = None, None
    if same_process and live['thread'] == thread:
        stamp, after, _ = antigravity.delivery_log(live['transcript'])
    rows, box = _agy_prompt_screen(entry, run, message)
    # A verified busy box admits an unknown spinner only when it has the queue footer and last row.
    check_queue = _antigravity_working_above(rows, box[0]) is not False
    if idle_only and check_queue:
        raise DraftUnverified()
    queued_before = _antigravity_queue_rows(rows, box[0]) if check_queue else []
    clipped_before = bool(queued_before) and len(queued_before) == box[0] - 1
    history_path = root / 'history.jsonl'
    history_mark = _antigravity_history_mark(history_path) if check_queue else None
    evidence = {'after': after, 'since': int(time.time()), 'key': antigravity.attempt_key(message)}
    if (sends := _pointer_sends.get()) is not None:
        sends.add(('entered', entry['id'], message))
    try:
        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Enter'], check=True, capture_output=True, timeout=5)
        for _ in range(8 if after is not None or check_queue else 0):
            time.sleep(.5)
            live = antigravity.live_entry([pid], root=root)
            if live.get('process_start') != entry['process_start']:
                break
            if not live.get('pending_conversation'):
                if live['thread'] != thread and not (pending and live.get('pending_thread') == thread):
                    break
                if after is not None:
                    stamp, _, confirmed = antigravity.delivery_log(live['transcript'], stamp, thread=live['thread'],
                                                                   root=live.get('agy_root') or entry.get('agy_root'),
                                                                   **evidence)
                    if confirmed:
                        verify({**entry, **live, 'pending_conversation': False}, run)
                        return 'submitted'
            if not check_queue:
                continue
            styled = capture(entry, run, styled=True, join_wrapped=True)
            lines = ANSI_SGR.sub('', styled).splitlines()
            if approval(styled, agent='antigravity') or (box := antigravity_input_box(lines, busy_ok=True)) is None:
                continue
            rows = [row.rstrip() for row in lines]
            queue = _antigravity_queue_rows(rows, box[0])
            if (_antigravity_has_queue_row(rows, box[0]) and _antigravity_queue_matches(queue[-1], message)
                    and not any(_prompt_draft_rows(entry, styled, lines, *box))
                    and (_antigravity_queue_advanced(queued_before, queue, clipped_before)
                         or _antigravity_history_matches(history_path, history_mark, thread, evidence['key']))):
                verify(entry, run)
                return 'queued'
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise DeliveryUnknown(evidence) from exc
    raise DeliveryUnknown(evidence)


def antigravity_command_submit(entry, message, run):
    """Keep the fixed waits and menu handling for Antigravity slash commands. B878: every Enter follows a fresh read
    that shows this command (_antigravity_wait_ready); a retry reads once."""
    _refuse_acp_screen_write(entry)
    time.sleep(.2)
    sent = ''.join(message.split())
    entered = False
    try:
        for attempt in range(4):
            ready = _antigravity_wait_ready(entry, run, message, poll=not attempt)
            if ready != 'ours':
                if attempt:
                    return  # The earlier Enter took effect during the retry pause.
                if ready == 'hidden':
                    raise RuntimeError(agy_unverified_box(entry))
                raise DraftError('The command did not reach the Antigravity input box, '
                                 'so Tether did not press Enter. Send it again.')
            entered = True  # send-keys can time out after tmux receives the key.
            try:
                run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Enter'], check=True, capture_output=True, timeout=5)
            except subprocess.CalledProcessError as refused:
                entered = bool(attempt) or not _tmux_no_target(refused)
                raise
            time.sleep(.3)
            try:
                draft = prompt_draft(entry, run)
            except PaneTooSmall:
                raise
            except RuntimeError as exc:
                if 'approval' in str(exc):
                    raise
                return  # The slash menu can replace the input box.
            if not any(draft):
                return
            if ((entry.get('_review') or '\n' not in message.strip())
                    and not ''.join(''.join(draft).split()).startswith(sent[:30])):
                return  # The command opened a menu.
            if attempt < 3:
                time.sleep(.2)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        if entered:
            raise DeliveryUncertain() from exc  # The command may have run (B1658).
        raise
    raise DraftError('The message reached the agent input but was not submitted. Clear it, then send again.')


def leave_scrollback(entry, run=subprocess.run, *, mode=None):
    """With tmux mouse mode on, a wheel scroll in the terminal puts the pane in copy mode, and every send was then refused.
    Sending a message means the person is done reading back, so leave copy mode (or view mode) first. Other modes stay."""
    if mode is None:
        mode = run([paths.TMUX, 'display-message', '-p', '-t', entry['id'], '#{pane_in_mode}\t#{pane_mode}'],
                   check=True, capture_output=True, text=True, timeout=5).stdout.strip()
    if mode in ('1\tcopy-mode', '1\tview-mode'):
        run([paths.TMUX, 'send-keys', '-t', entry['id'], '-X', 'cancel'], check=True, capture_output=True, timeout=5)


DRAFT_PLACEHOLDER = re.compile(r'\[(?:Pastedtext#\d+(?:\+\d+lines)?|PastedContent\d+chars|Image#\d+)\]')
CLAUDE_DRAFT_PLACEHOLDER = re.compile(r'\[(?:Pastedtext#\d+(?:\+\d+lines?)?|PastedContent\d+chars|Image#\d+)\]')
IMAGE_SUFFIX = r'\.(?i:png|jpe?g|gif|webp)'


def _collapsed_draft(draft, agent=None):
    # A placeholder can wrap across visual rows. Its label cannot identify the hidden content.
    # Claude 2.1.346 uses singular "+1 line" for 1-newline collapsed pastes; keep other agents unchanged.
    pattern = (CLAUDE_DRAFT_PLACEHOLDER
               if agent == 'claude' or (agent is None and getattr(draft, 'claude_wrap', False))
               else DRAFT_PLACEHOLDER)
    return pattern.search(''.join(draft).replace(' ', ''))


def _codex_draft_matches(draft, message, *, scrolled=False):
    shell = bool(getattr(draft, 'codex_shell', None))
    if shell != message.startswith('!'):
        return False  # Enter would run a message as a command, or send a command to the model as text.
    if shell:  # The "!" is the marker, so it takes no cell of the first row.
        message, first = message[1:], draft[0][1:]
        draft = _DraftRows([first, *draft[1:]], complete=draft.complete, height=draft.height, width=draft.width)
    try:
        expected = codex_wrap.rows(message, draft.width)
    except Exception as exc:
        raise DraftUnverified() from exc
    if scrolled:
        if not draft or len(expected) <= len(draft):
            return False
        expected = expected[-len(draft):]
    # capture-pane drops right padding, including any drawn ASCII spaces. Tabs
    # already occupy one space in the composer. Keep empty rows and all other
    # characters. A literal newline is indistinguishable only at an identical wrap.
    return [row.rstrip(' ') for row in draft] == [row.rstrip(' ') for row in expected]


def _codex_shell_refusal(message):
    """Why Codex would not run this "!" message as a shell command, or None (rust-v0.170.0 to rust-v0.180.0; B1287).
    A "!" alone only shows help. A paste over 1000 characters becomes a label, and Codex sends that text to the model
    (QueuedInputAction::Literal)."""
    if not message[1:].strip():
        return 'Codex runs nothing for "!" alone, so Tether typed nothing. Add a command after the "!".'
    if len(message) > 1000:
        return ('Codex sends a pasted command over 1000 characters to the model as text instead of running it, so Tether '
                'typed nothing. Shorten the command or put it in a script.')
    return None


def _codex_unchecked_refusal(empty, message, parts):
    """Whether a send to a Codex version outside CODEX_EXACT_WRAP_VERSIONS is expected to fail its draft check, so
    Tether refuses before the paste and leaves the box empty (B1181). codex_wrap only predicts the rows here: a row it
    gets wrong for this version costs a refusal, and the check after the paste still decides about Enter."""
    if _uploaded_pictures(message):
        return True  # _codex_picture_labels needs the version's wrap.
    if len(parts) > 1 or len(message) > 1000:
        return False  # Text with pictures is left for the user to review; a longer text collapses into one label.
    pane_width = getattr(empty, 'pane_width', None)
    shell = message.startswith('!')
    try:
        rows = codex_wrap.rows(message[shell:], pane_width - 3)
    except Exception:  # No width, or text the model cannot draw: only the check after the paste can tell.
        return False
    rows[0] = '!' * shell + rows[0]
    shown = _DraftRows([row.rstrip(' ') for row in rows], complete=True, height=len(rows), width=empty.width)
    shown.codex_shell = shell
    return not _pending_draft(shown, message)


def _codex_parts_shown(draft, parts, image):
    """True when the Codex draft shows exactly the parts pasted so far: an upload path as its [Image #N] placeholder,
    and text as typed or as one pasted-text placeholder. Spaces and wraps are not compared (B1323 review r3 #2)."""
    def token(match):
        return '\0' if match.group().startswith('[Image #') else '\1'

    shown = re.sub(r'\s+', '', EXACT_DRAFT_PLACEHOLDER.sub(token, ' '.join(draft)))
    pattern = ''
    for part in parts:
        if re.fullmatch(image, part):
            pattern += '\0'
        elif text := re.sub(r'\s+', '', part):
            pattern += f'(?:{re.escape(text)}|\1)'
    return bool(pattern) and re.fullmatch(pattern, shown) is not None


def _claude_wrap_word(rows, word, width):
    """Port wrap-ansi's hard word break for one space-free token."""
    cells = _terminal_columns(rows[-1])
    for char in word:
        char_cells = _terminal_columns(char)
        if cells + char_cells > width and cells > 0:
            rows.append('')
            cells = 0
        rows[-1] += char
        cells += char_cells


def _claude_wrap_line(line, width):
    """Port wrap-ansi({hard: true, trim: false}) on one logical line (no newline)."""
    rows = ['']
    for index, word in enumerate(line.split(' ')):
        cells = _terminal_columns(rows[-1])
        word_cells = _terminal_columns(word)
        if index:
            if cells >= width:
                rows.append(' ')
                cells = 1
            else:
                rows[-1] += ' '
                cells += 1
        if word_cells > width:
            _claude_wrap_word(rows, word, width)
        else:
            if cells + word_cells > width and cells > 0:
                rows.append('')
                cells = 0
            rows[-1] += word
    return rows


def _claude_pending_draft(draft, message):
    """Verify a Claude composer capture against wrap-ansi({hard: true, trim: false}).

    Claude replaces each tab with four ASCII spaces before wrapping and strips leading ASCII spaces on wrapped
    continuation rows. capture-pane drops trailing ASCII spaces, so they cannot be compared. The last row shows them
    only when Claude draws its own cursor after them, as 2.1.337 did: then they must match. 2.1.358 does not, and a
    message that ends with spaces looks the same as one without them (B1389). Claude trims them on Enter.
    Refuses missing/non-positive width or any row wider than the composer width (inconsistent geometry).
    """
    width = getattr(draft, 'width', None)
    if width is None or width <= 0:
        return False
    text = message.replace('\t', '    ')
    shell = getattr(draft, 'claude_shell', False)
    if shell:
        if not text.startswith('!'):
            return False
        text = text[1:]
    if any(_terminal_columns(row) > width + (1 if shell and index == 0 else 0)
           for index, row in enumerate(draft)):
        return False
    expected = []
    for line_index, line in enumerate(text.split('\n')):
        for vis_index, row in enumerate(_claude_wrap_line(line, width)):
            if vis_index > 0:
                row = row.lstrip(' ')
            if shell and line_index == 0 and vis_index == 0:
                row = '!' + row
            expected.append(row)
    shown = bool(draft) and draft[-1].endswith(' ')
    last = len(expected) - 1
    return list(draft) == [row if shown and index == last else row.rstrip(' ') for index, row in enumerate(expected)]


def _pending_draft(draft, message):
    if not any(draft) or _collapsed_draft(draft):
        return False
    if getattr(draft, 'exact_codex_wrap', False):
        return _codex_draft_matches(draft, message)
    if getattr(draft, 'claude_wrap', False):
        return _claude_pending_draft(draft, message)
    if getattr(draft, 'codex_shell', None) not in (None, message.startswith('!')):
        return False  # As in _codex_draft_matches.
    width = getattr(draft, 'width', None)
    offset = 0
    for index, row in enumerate(draft):
        if not message.startswith(row, offset):
            return False
        offset += len(row)
        if index == len(draft) - 1:
            return offset == len(message)
        separator = message[offset:offset + 1]
        # The capture cannot distinguish a newline typed where a wrap would fall from the wrap itself.
        if separator == '\n':
            offset += 1
            continue
        following = draft[index + 1]
        if width is None or width <= 0 or not row or not following:
            return False
        cells = _terminal_columns(row)
        if separator == ' ':
            word = re.split(r'[ \n]', message[offset + 1:], maxsplit=1)[0]
            if not word or cells + 1 + _terminal_columns(word) <= width:
                return False
            offset += 1
        # A wide character that does not fit moves to the next row and leaves the last cell empty.
        elif (not separator or row[-1].isspace() or following[0].isspace()
              or cells > width or cells + _terminal_columns(following[0]) <= width):
            return False
    return False


TYPED_STAMP = '@tether_keys_at'  # pane option: when the pane view last typed in the pane, in epoch seconds


def _typed_in_pane(entry, run, since, *, require_stamp=False):
    """Whether a person may have typed in the pane in whole second `since` or later. Claude and Codex, before each Enter.

    A screen cannot prove whitespace: a newline typed where the wrap falls, or a tab typed for a space, draws the same
    rows as the message (Codex review r1 of B1358). So Enter also needs proof that nobody typed while Tether pasted.
    tmux moves #{client_activity} (whole seconds) on each key or mouse event of an attached client, such as Termius or
    the whole-window terminal view. The pane view types with send-keys, which moves no client activity, so it stamps
    TYPED_STAMP on the pane first, except for a plain wheel step (B1437). A tie counts as typed. With require_stamp=True (labels that hide the paste), a missing
    TYPED_STAMP refuses instead of passing. A failed lookup or an unexpected answer raises DraftUnverified.
    Not seen: send-keys from programs outside Tether. Tether's own writers wait for SEND_LOCK."""
    pane = entry['id']
    try:
        if not re.fullmatch(r'%\d+', pane):
            raise ValueError(pane)
        stamp = run([paths.TMUX, 'show-options', '-pqv', '-t', pane, TYPED_STAMP],
                    check=True, capture_output=True, text=True, timeout=5).stdout.strip()
        # The client's current window holds this pane: a key from it may have reached the pane.
        clients = run([paths.TMUX, 'list-clients', '-F',
                       '#{client_activity}\t#{client_control_mode}\t#{P:#{?#{==:#{pane_id},%s},1,}}' % pane],
                      check=True, capture_output=True, text=True, timeout=5).stdout.splitlines()
        if require_stamp and not stamp:
            raise ValueError('missing typing stamp')
        if stamp and not re.fullmatch(r'\d+(?:\.\d*)?', stamp):
            raise ValueError(stamp)
        if stamp and float(stamp) >= since:
            return True
        for line in clients:
            shown = re.fullmatch(r'(\d+)\t([01])\t(1?)', line)
            if not shown:
                raise ValueError(line)
            if shown[3] and shown[2] == '0' and int(shown[1]) >= since:
                return True
        return False
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise DraftUnverified() from exc


# Where Claude collapses a bracketed paste into "[Pasted text #N]": (newlines, UTF-16 code units). A paste collapses at
# that many newlines or more, or at more code units. Measured live on a 120-column tab; line wrap does not count.
# 2.1.346: 800 ASCII and 400 emoji stay, 801 and 401 collapse; 2 newlines stay, 3 collapse (B1343 round 3).
CLAUDE_PASTE_LIMITS = {'2.1.336': (3, 800), '2.1.346': (3, 800)}
# An unmeasured or unreadable version gets the strictest measured limits.
CLAUDE_PASTE_STRICTEST = (min(lines for lines, _ in CLAUDE_PASTE_LIMITS.values()),
                          min(units for _, units in CLAUDE_PASTE_LIMITS.values()))


def _paste_too_long(agent, version, message, parts):
    if agent == 'claude':
        lines, units = CLAUDE_PASTE_LIMITS.get(version, CLAUDE_PASTE_STRICTEST)
        # Claude replaces each tab with 4 spaces before checking the 800 UTF-16 unit limit (measured live on 2.1.346).
        expanded = message.replace('\t', '    ')
        return expanded.count('\n') >= lines or len(expanded.encode('utf-16-le')) > 2 * units
    if agent == 'codex' and version == '0.172.0':
        return any(len(part) > 1000 for part in parts)
    return False


def _codex_draft_exceeds_rows(message, width, visible):
    """Prove overflow at the composer width without assuming unverified wrap points."""
    for line in message.split('\n'):
        if re.fullmatch(r'[A-Za-z0-9]+(?: [A-Za-z0-9]+)*', line):
            words = line.split(' ')
            if all(len(word) <= width for word in words):
                # Codex packs these words left to right. Count the text rows it needs.
                columns = 0
                for word in words:
                    next_columns = columns + bool(columns) + len(word)
                    if next_columns > width:
                        visible -= 1
                        next_columns = len(word)
                    columns = next_columns
                visible -= 1
                continue
        # Ignore hanging whitespace and cap every cluster at the row width to prove a minimum row count.
        cells = _codex_minimum_cells(line, width)
        visible -= 1 + max(0, cells - 1) // width
    return visible < 0


def _claude_placeholder_number(draft, message):
    """The verified paste counter #N when `draft` is Claude's exact collapsed placeholder for `message`, else None."""
    if not getattr(draft, 'complete', True) or getattr(draft, 'claude_shell', False):
        return None
    if not _paste_too_long('claude', '2.1.336', message, [message]):
        return None
    lines = message.count('\n')
    suffix = f' +{lines} line{"s" if lines != 1 else ""}' if lines else ''
    label = ''.join(draft).replace(' ', '')
    match = re.fullmatch(rf'\[Pastedtext#([1-9]\d*){re.escape(suffix.replace(" ", ""))}\]', label)
    if not match:
        return None
    placeholder = f'[Pasted text #{match[1]}{suffix}]'
    return match[1] if _claude_pending_draft(draft, placeholder) else None


def _uploaded_image():
    """The pattern of one uploaded picture's path. uploads.save writes no spaces into it."""
    return rf'{re.escape(str(uploads.ROOT))}/[A-Za-z0-9._-]+{IMAGE_SUFFIX}'


def _uploaded_pictures(message):
    """How many pictures `message` holds when it is only uploaded pictures, as the composer joins them, else 0."""
    image, found = _uploaded_image(), message.split(' ')
    return len(found) if all(re.fullmatch(image, path) for path in found) else 0


def _claude_picture_labels(draft, message):
    """The exact labels, such as "[Image #4] [Image #5]", when `draft` is Claude's form of a message of only uploaded
    pictures, else None. Claude turns such a paste into one label for each path, numbered in order (2.1.357, B1629).
    A label does not show which picture it holds: the caller also needs an empty box before the paste, the same
    labels at Enter, and proof that nobody typed."""
    if not getattr(draft, 'complete', True) or getattr(draft, 'claude_shell', False):
        return None
    count = _uploaded_pictures(message)
    first = re.match(r'\[Image#([1-9]\d*)\]', ''.join(draft).replace(' ', ''))
    if not count or not first:
        return None
    labels = ' '.join(f'[Image #{int(first[1]) + index}]' for index in range(count))
    return labels if _claude_pending_draft(draft, labels) else None


def _codex_picture_parts(message):
    """The separate pastes for a Codex message: each uploaded picture alone, and the text between them. Codex adds a
    space after a picture's label itself, so the text after a picture leaves its first space out."""
    pieces = re.split(rf'(?<!\S)({_uploaded_image()})(?=\s|$)', message)
    return [part for index, piece in enumerate(pieces)
            if (part := piece.removeprefix(' ') if index and not index % 2 else piece)]


def _codex_picture_text(parts, *, box=False):
    """The text of these pastes in Codex. It numbers the pictures' labels from 1 in an empty box and adds a space after
    each one (0.177.3, B1631; with text, B1675). box: as the box shows it, with a part over 1000 characters as one label
    with its length. Codex records the full text (expand_pending_pastes in chat_composer.rs)."""
    text, count = '', 0
    for part in parts:
        if re.fullmatch(_uploaded_image(), part):
            count += 1
            text += f'[Image #{count}] '
        else:
            text += f'[Pasted Content {len(part)} chars]' if box and len(part) > 1000 else part
    return text


def _codex_picture_labels(draft, message):
    """The exact box text when `draft` is Codex's form of a message with uploaded pictures, else None. As for Claude, a
    label does not show what it holds, so the caller needs the same proofs. Only a version whose wrap Tether knows: the
    last space can add a row."""
    if not getattr(draft, 'complete', True) or not getattr(draft, 'exact_codex_wrap', False):
        return None
    parts = _codex_picture_parts(message)
    if EXACT_DRAFT_PLACEHOLDER.search(message) or not any(re.fullmatch(_uploaded_image(), part) for part in parts):
        return None  # Typed text that looks like a label, or no picture.
    labels = _codex_picture_text(parts, box=True)
    return labels if _codex_draft_matches(draft, labels) else None


def _picture_labels(agent, draft, message):
    return (_claude_picture_labels if agent == 'claude' else _codex_picture_labels)(draft, message)


def _long_draft(agent, draft, message):
    """Check the shape and all the text that the agent exposes for a long paste."""
    if getattr(draft, 'scrolled', False):
        if _collapsed_draft(draft, agent) or draft.width is None or draft.width <= 0:
            return False
        if getattr(draft, 'exact_codex_wrap', False):
            # The exact rows prove the overflow. The minimum below can count too few rows and refuse a real draft (B1426).
            return _codex_draft_matches(draft, message, scrolled=True)
        if not _codex_draft_exceeds_rows(message, draft.width, len(draft)):
            return False
        offset = len(message)
        for index in range(len(draft) - 1, -1, -1):
            row = draft[index]
            if not message.endswith(row, 0, offset):
                return False
            offset -= len(row)
            if index and (message[offset - 1:offset] == '\n'
                          or message[offset - 1:offset] == ' ' and not message.endswith(draft[index - 1], 0, offset)):
                offset -= 1
        return offset > 0 and _pending_draft(draft, message[offset:])
    if not getattr(draft, 'complete', True):
        return False
    if agent == 'claude':
        return _claude_placeholder_number(draft, message) is not None
    label = ''.join(draft).replace(' ', '')
    return (agent == 'codex' and len(message) > 1000
            and label == f'[PastedContent{len(message)}chars]')


# (stage, pane, text): submit records 'pasted' once tmux may have taken the paste, 'entered' once it pressed or may have
# pressed Enter, and 'unsent' when it refused its first Enter or tmux refused the key. tracked_tether_delivery reads it
# to decide whether a failed send's pointer file can go.
_pointer_sends = ContextVar('pointer_sends', default=None)
# tmux errors from a failed target or server lookup: tmux stops before it sends a key.
_TMUX_NO_TARGET = re.compile(r"can't find (?:pane|window|session)|no server running|error connecting to")


def _tmux_no_target(refused):
    stderr = refused.stderr or b''
    return bool(_TMUX_NO_TARGET.search(stderr.decode('utf-8', 'replace') if isinstance(stderr, bytes) else stderr))


def needs_prompt_file(entry, text):
    """Whether a paste of exactly `text` could collapse into a placeholder, so Tether sends a file pointer instead.
    Every agent keeps the B350 limits; Claude adds the limits measured for its version, or the strictest for a new one."""
    version = (_agent_version(entry) or '').removeprefix('v')
    return (text.count('\n') >= 3 or len(text.encode('utf-16-le')) > 1600
            or _paste_too_long(entry['agent'], version, text, [text]))


@contextmanager
def tracked_tether_delivery(entry, text, label, kind, *, tabs=None, sender=None, body=None, prepare_draft=None,
                            keep_pasted=True):
    """Bind the receipt before touching the draft, and write a long prompt only after that check.
    body: the part of text that the chat shows from the prompt file (B1395); it must end text.
    After a failed send, the pointer's file stays while someone may still press Enter on the pasted pointer.
    It follows what Tether knows about Enter (B1343 rule A). It goes when the agent cannot have the pointer: tmux never
    took the paste, Tether refused Enter on a draft it could read, or tmux refused the Enter key. It stays when the
    pointer may be sent: Enter may have reached the agent, or the draft was unreadable and the error says to press Enter.
    keep_pasted: no longer changes the cleanup; rule A is the same for every sender. Callers may still pass it."""
    import continuations
    import injected_prompts

    full, marker = continuations.prepare(entry, text)
    # Receipts append a blank line and a line with a 16-digit delivery ID.
    probe = full + '\n\n[Tether id 0000000000000000]' if injected_prompts.keeps_receipts(entry) else full
    path = None
    delivery = full
    if needs_prompt_file(entry, probe):
        path = (paths.CACHE / 'prompt-files' / f'{uuid.uuid4().hex}.txt').absolute()
        delivery = f'{label} Read the full text in {shlex.quote(str(path))}'
    created = False
    sends = set()
    try:
        with injected_prompts.track_send(entry, delivery, kind, tabs=tabs, sender=sender,
                                         body=body if path is not None else None) as wire:
            if path is not None and needs_prompt_file(entry, wire):
                # The exact text on the wire, with the receipt lines: a long or multi-line file path can make the
                # pointer collapse too. Refuse before the draft or the file changes.
                raise DraftUnverified(too_long=True)
            if prepare_draft is not None:
                prepare_draft()
            if path is not None:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with open(path, 'x', encoding='utf-8', newline='',
                              opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
                        created = True
                        output.write(full)
                except OSError as exc:
                    raise RuntimeError('Could not save the full Tether message.') from exc
            token = _pointer_sends.set(sends) if created else None
            try:
                yield wire
            finally:
                if token is not None:
                    _pointer_sends.reset(token)
    except DeliveryUncertain:
        raise  # The agent may already have received the pointer.
    except Exception as exc:
        # Check `created` first: `wire` is unbound when the receipt failed before it yielded.
        if created and entry.get('agent') in ENTER_POLL:
            pasted = ('pasted', entry['id'], wire) in sends
            refused = ('unsent', entry['id'], wire) in sends and ('entered', entry['id'], wire) not in sends
            if not pasted or refused:
                try:
                    path.unlink(missing_ok=True)
                except OSError as cleanup:
                    exc.add_note(f'Could not remove the unsent Tether message file: {cleanup}')
                else:
                    if pasted and isinstance(exc, DraftUnverified):
                        # The pointer may still sit in the draft, and it now names a missing file.
                        raise DraftUnverified(stale_pointer=True, unchecked=exc.unchecked) from (exc.__cause__ or exc)
        raise


    if marker:
        # The handoff wrapper exceeds the line limit. Its text went into the file with the message.
        try:
            continuations.sent(entry, marker)
        except OSError as exc:
            raise DeliveryUncertain(DeliveryUncertain.HANDOFF_MESSAGE) from exc


def wait_for_draft(entry, run, *, present, budget, submitted=None, expected_restore=None, allow_scrolled=False,
                   expected_rows=None, pictures=None, blank_hint=False, startup_by=None):
    """Wait for bracketed paste to appear, or check the draft after Enter. `pictures`: the labels that stand for
    `submitted` in the box (_picture_labels). `blank_hint`: a draft may have a blank Codex hint row;
    see codex_send_menu for its values.
    `startup_by`: after Enter, wait until then while Codex holds the message for its startup (B1364). With no budget
    this returns the held draft at once, with `starting` set."""
    options = {'_size_retry': False, '_known_box': True, 'busy_ok': True} if expected_rows is not None else {}
    if blank_hint:
        options['_blank_hint'] = blank_hint
    if startup_by is not None:
        options['_startup'] = True
    deadline = time.monotonic() + budget
    while True:
        error = None
        try:
            draft = prompt_draft(entry, run, **options)
            if not getattr(draft, 'complete', True) and not (allow_scrolled and getattr(draft, 'scrolled', False)):
                raise RuntimeError('The full input box is not visible.')
        except (PaneTooSmall, OSError, subprocess.SubprocessError) as exc:
            if present:
                raise DraftUnverified() from exc
            raise
        except (DraftError, DraftUnverified):
            raise
        except RuntimeError as exc:
            if submitted is not None and isinstance(exc, _PickerOpen):
                command = submitted.split(maxsplit=1)[0].lower() if submitted.startswith('/') else ''
                known = _COMMAND_PICKERS[entry['agent']].get(command)
                if known == exc.title if known else blank_hint == 'command' and exc.title is None:
                    return []  # The verified slash command opened its picker or panel after Enter.
                raise
            if 'approval' in str(exc):
                if present:  # Enter would answer the approval, so do not ask for it
                    raise DraftUnverified(question=entry['agent'] == 'claude') from exc
                raise
            error = exc
            draft = None  # Wait through a redraw: the input box may be missing for a frame.
        if expected_rows is not None and draft is not None and (
                not _input_draft_complete(entry['agent'], draft) or (any(draft) and draft != expected_rows)):
            raise DraftUnverified()
        if submitted is not None and any(draft or ()):
            if expected_restore is not None and _pending_draft(draft, expected_restore):
                return []  # Claude restored the caller's stash after accepting the message.
            if not _pending_draft(draft, submitted) and (
                    pictures is None or _picture_labels(entry['agent'], draft, submitted) != pictures):
                raise DraftUnverified()
        if getattr(draft, 'starting', False) and any(draft):
            if not budget:
                return draft
            now = time.monotonic()
            if now >= startup_by:
                raise DeliveryUncertain(DeliveryUncertain.STARTUP_MESSAGE)
            deadline = max(deadline, now + budget)  # The next screen gets the usual time to settle.
            time.sleep(min(.05, startup_by - now))
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0 or draft is not None and bool(any(draft)) == present:
            if error is not None:
                if present:
                    raise DraftUnverified(question=entry['agent'] == 'claude' and isinstance(error, _PickerOpen)) from error
                raise error
            return draft or []
        time.sleep(min(.05, remaining))


AGY_MENU_HINTS = agy_hints('  ↑/↓ Navigate · enter Select')
# B878: a slash command can open a list under the composer. Enter picks the list's highlighted row, not the typed text.
# The slash menu of agy 1.5.25: one highlighted row, other rows, "↓ N more" rows, the key legend, then the footer.
AGY_MENU_LEGENDS = agy_hints('  ↑/↓ Navigate · enter Select · tab Complete')
AGY_MENU_ROW = re.compile(r'(> |  )(/\S+)(?: \(([^)]*)\))?(?: {2,}\S.*)?')
AGY_MENU_MORE = re.compile(r'   [↑↓] \d+ more')
# The footer under the menu: the hint alone, or the hint and agy's status column in a form the 1.5.25–1.5.28 captures
# show (B878 review 3, B1304: a closed list, never free text). A new model or mode refuses with the version hint.
# Gemini 4 Carbon: Vertex AI test tabs (B1145, carbon_help_settled_w*).
# Gemini 4 Neon and auto/plan modes: agy 1.5.28 captures (fixtures/antigravity_1.5.28_menus/).
# Names without the 4, and Helium: agy 1.6.1, live (O1). agy takes the names from its server, so both forms stay.
AGY_KNOWN_MODELS = ('Gemini 4 Hydrogen', 'Gemini 4 Carbon', 'Gemini 4 Neon',
                    'Gemini Hydrogen', 'Gemini Carbon', 'Gemini Neon', 'Gemini Helium')
AGY_KNOWN_EFFORTS = ('low', 'medium', 'high', 'xhigh')
AGY_KNOWN_MODES = ('', 'accept-edits · ', 'auto · ', 'plan · ')
# Orchestrator: its planner's model and effort follow the name. agy leaves both out when the row is too narrow for them
# (live, 1.6.3, every mode from 120 to 32 columns). The planners and efforts are the ones its picker offers (B1560).
AGY_ORCHESTRATOR_STATUS = ('Orchestrator',
                           *(f'Orchestrator · Gemini Neon · {effort}' for effort in ('low', 'medium', 'high', 'xhigh')),
                           *(f'Orchestrator · Gemini Carbon · {effort}' for effort in ('low', 'medium', 'high')))
AGY_MENU_STATUS = frozenset(mode + status for mode in AGY_KNOWN_MODES for status in (
    *(f'{model} · {effort}' for model in AGY_KNOWN_MODELS for effort in AGY_KNOWN_EFFORTS), *AGY_ORCHESTRATOR_STATUS))
AGY_TASKS_STATUS = re.compile(r'(.+) · [1-9]\d* task\(s\) · /tasks')


def _antigravity_known_status(status):
    tasks = AGY_TASKS_STATUS.fullmatch(status)
    return (tasks[1] if tasks else status) in AGY_MENU_STATUS


def _antigravity_menu_footer(row):
    if row == AGY_BUSY_HINT:
        return True
    if not row.startswith(AGY_BUSY_HINT + '  '):
        return False
    return _antigravity_known_status(row[len(AGY_BUSY_HINT):].strip())


# agy 1.6.0 ends the last row of its own open chooser with this text, after the mode, model, effort and task count
# (1.6.4, B1544) or, on a narrow pane, in their place. Below 43 columns it cuts "esc to cancel" to keep the text whole
# (live, every width from 30 to 60 columns). Two agy programs that both wait each show 1, so the count is of this
# program's conversations: another count means a question this chooser does not show, and refuses.
AGY_NEEDS_YOU = '⚑ 1 needs you · alt+[ agents'


def _agy_needs_you_footer(row, width):
    """True for the last row of an agy 1.6.0 chooser exactly as captured, in a pane of this width. Only _agy_chooser
    takes it: the slash menu and the composer never showed it."""
    room = width - len('  ' + AGY_NEEDS_YOU)
    if 0 <= room < len(AGY_BUSY_HINT):
        return row == AGY_BUSY_HINT[:room] + '  ' + AGY_NEEDS_YOU
    if not row.startswith(AGY_BUSY_HINT + '  ') or not row.endswith(AGY_NEEDS_YOU):
        return False
    status = row[len(AGY_BUSY_HINT):-len(AGY_NEEDS_YOU)]
    return not status.strip() or (
        status.endswith(' · ') and _antigravity_known_status(status.strip().removesuffix(' ·')))


def _antigravity_draft_footer(row):
    """B878 confirm round: the footer under a composer that holds a command and no menu. The agy 1.5.25 and 1.5.26
    captures show only the right-aligned status there (no hint), so nothing else passes."""
    return row.startswith('  ') and _antigravity_known_status(row.strip())


def _antigravity_slash_menu(rows, end, *, allow_narrow_legend=False):
    """The highlighted command names (the name and its aliases) of the slash menu below the composer's bottom rule
    at rows[end], or None when the rows below are not exactly that menu."""
    below = [row for row in rows[end + 1:] if row]  # agy draws a blank row above the legend
    width = len(rows[end])
    legends = [legend if not allow_narrow_legend else legend[:width].rstrip() for legend in AGY_MENU_LEGENDS]
    if len(below) < 3 or len(legends[0]) < len(AGY_MENU_HINTS[0]) or below[-2] not in legends \
            or not _antigravity_menu_footer(below[-1]):
        return None
    names = None
    for row in below[:-2]:
        if AGY_MENU_MORE.fullmatch(row):
            continue
        match = AGY_MENU_ROW.fullmatch(row)
        if not match:
            return None
        if match[1] == '> ':
            if names is not None:
                return None
            names = [match[2]] + ['/' + alias.strip() for alias in (match[3] or '').split(',') if alias.strip()]
    return names


def antigravity_command_screen_ready(lines, command, *, allow_narrow_legend=False):
    """Verify a single-row Antigravity slash command in the composer, its highlighted menu row, and its footer."""
    box = antigravity_input_box(lines)
    if box is None:
        return False
    start, end = box
    rows = [line.rstrip() for line in lines]
    if end != start + 1 or rows[start] != f'> {command}':
        return False
    if plain := _antigravity_composer(rows):
        return _antigravity_draft_footer(plain[2])
    names = _antigravity_slash_menu(rows, end, allow_narrow_legend=allow_narrow_legend)
    return names is not None and command in names


AGY_UNCHECKABLE = ('Tether checks an Antigravity command on screen before it presses Enter, and it cannot check '
                   'line breaks or wide characters there. Tether sent nothing. Send this command from the tab.')
AGY_LEADING_SPACE = ('Antigravity does not open its command menu for a command after a space, so Tether cannot check '
                     'what Enter would do. Tether sent nothing. Remove the space before the slash and send again.')


def antigravity_command_checkable(message):
    """B878: agy draws a wrapped row and a line break alike, and wraps by terminal columns. Only a one-line command
    of one-column characters can be checked on screen (East Asian width W, F or A, combining and format characters
    refuse)."""
    return '\n' not in message and not any(
        unicodedata.east_asian_width(char) in 'WFA' or unicodedata.combining(char)
        or unicodedata.category(char) in ('Mn', 'Me', 'Cf') for char in message)


def _antigravity_draft_layout(rows, message, width):
    """B878: compare the composer rows with a one-line command of one-column characters: 'match', 'differs', or
    'ambiguous' when the command is wider than the composer, so agy wraps it and a wrap looks like a line break."""
    text = message.rstrip()
    if len(text) > width:
        return 'ambiguous'
    return 'match' if rows == [text] else 'differs'


def _antigravity_choice_list(rows, command):
    """True when agy 1.5.25 shows a list of argument choices (`/model gemini`) under a composer that starts with command."""
    end = next((i for i in reversed(range(len(rows))) if re.fullmatch(r'─{3,}', rows[i])), None)
    if end is None:
        return False
    below = [row for row in rows[end + 1:] if row]
    if not (len(below) >= 3 and below[0].startswith('> ') and not below[0].startswith('> /')
            and below[-2].startswith(AGY_MENU_HINTS) and below[-1].startswith(AGY_BUSY_HINT)):
        return False
    box = _antigravity_composer(rows[:end + 1])
    return bool(box and box[1] == end and rows[box[0]].split()[1:2] == [command])


def _antigravity_command_ready(entry, run, message):
    """B878: read one screen right before Enter on a slash command. 'ours' when the composer holds exactly this
    command and Enter runs it, 'hidden' when the composer is hidden or unknown, 'empty' when it is empty. Raises
    when the composer holds other text, or when Enter would pick a different row from a list under the composer."""
    styled = capture(entry, run, styled=True, join_wrapped=True)
    screen = ANSI_SGR.sub('', styled)
    if approval(screen, agent=entry.get('agent')):
        raise RuntimeError('An approval appeared during delivery. Check Termius before retrying.')
    lines = screen.splitlines()
    rows = [line.rstrip() for line in lines]
    command = message.split()[0]
    box = antigravity_input_box(lines)
    if box is None:
        if _antigravity_choice_list(rows, command):
            raise DraftError(f'Antigravity shows a list of choices for {command}. Enter would pick its highlighted '
                             'row instead of your text, so Tether did not press Enter. Choose in the tab.')
        return 'hidden'
    start, end = box
    if not any(_prompt_draft_rows(entry, styled, lines, start, end)):
        return 'empty'
    # B878 confirm round: compare the rows as drawn. The shared reader strips them, so a space after the '> '
    # separator would look like no space. Only the separator itself is cut; any other text keeps its spaces.
    if not rows[start].startswith('> '):
        raise DraftError('The agent input changed during delivery. Check the terminal before retrying.')
    draft = [rows[start][2:], *rows[start + 1:end]]
    # The content column of agy 1.5.25 is 3 narrower than the rule above the composer (47 at 50 columns).
    layout = _antigravity_draft_layout(draft, message, len(rows[start - 1]) - 3)
    if layout == 'ambiguous':
        raise DraftError('This command is too long for Tether to check on screen: Antigravity wraps it, and a '
                         'wrapped row looks the same as a line break. Tether did not press Enter. Send it from the '
                         'tab, or make it shorter.')
    if layout != 'match':
        raise DraftError('The agent input changed during delivery. Check the terminal before retrying.')
    if plain := _antigravity_composer(rows):
        # No menu: Enter sends the composer text. The footer must be a known one too (B878 confirm round).
        if not _antigravity_draft_footer(plain[2]):
            raise DraftError('Tether cannot verify the Antigravity screen under the input box, so it did not press '
                             'Enter. Check the tab before you retry.' + agy_screen_changed(entry))
    else:
        # Only the slash menu branch found the box. Enter runs the menu's highlighted row.
        names = _antigravity_slash_menu(rows, end)
        if names is None:
            raise DraftError('Tether cannot verify the Antigravity command menu, so it did not press Enter. '
                             'Check the tab before you retry.' + agy_screen_changed(entry))
        if command not in names:
            raise DraftError(f'Antigravity’s command menu highlights {names[0]}, not {command}, so Tether did not '
                             'press Enter. Check the tab before you retry.')
    return 'ours'


AGY_LATE_READ = ('Tether could not read the Antigravity input box in time, so it did not press Enter. '
                 'Check the tab before you retry.')


def _antigravity_wait_ready(entry, run, message, *, poll):
    """Read the composer before an Enter. A read counts only when it starts and ends within AGY_COMMAND_BUDGET of
    the call (B878 review 3). With poll, read again until the command shows (a loaded host can draw the paste
    late); the last read that counts decides. Without one that counts, refuse."""
    deadline = time.monotonic() + AGY_COMMAND_BUDGET
    outcome = None
    while time.monotonic() < deadline:
        verify(entry, run)
        if time.monotonic() >= deadline:
            break
        try:
            result = _antigravity_command_ready(entry, run, message)
        except DraftError as exc:
            result = exc
        if time.monotonic() > deadline:
            break  # it ended late, so it does not count
        outcome = result
        if outcome == 'ours' or not poll:
            break
        time.sleep(max(0., min(.05, deadline - time.monotonic())))
    if outcome is None:
        raise DraftError(AGY_LATE_READ)
    if isinstance(outcome, DraftError):
        raise outcome
    return outcome


# B878: how long the first Enter on an Antigravity slash command waits for the paste to show after the pause.
AGY_COMMAND_BUDGET = .8


def send_input_draft(entry, expected_rows, run=subprocess.run):
    """Submit a verified, unchanged draft. The caller holds the screen write reservation."""
    verify(entry, run)
    entry = _input_draft_entry(entry)
    facts = _idle_status_facts(entry, run)
    try:
        rows = prompt_draft(entry, run, _size_retry=False, _known_box=True, _idle_facts=facts)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise InputDraftNotReady(entry) from exc
    if rows != expected_rows or not _input_draft_complete(entry['agent'], rows):
        raise DraftChanged
    try:
        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Enter'], check=True, capture_output=True, timeout=5)
        remaining = wait_for_draft(entry, run, present=False, budget=1.5, expected_rows=expected_rows)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise DeliveryUncertain('Could not confirm delivery. Check the terminal before retrying.') from exc
    if any(remaining):
        name = {'claude': 'Claude', 'codex': 'Codex', 'antigravity': 'Antigravity'}[entry['agent']]
        raise DraftError(f'{name} did not take Enter. Check the terminal.')


# Seconds between the checks after the paste and Enter. Claude keeps the old 0.2 s pause: on the first sends to a new tab,
# 0.2 s from the paste missed 9 of 15 first Enters, 0.2 s after the checks 2 of 10, 0.35 s after the checks 3 of 10.
# The retry below recovers a miss. Codex took an immediate Enter in 40 of 40 live sends (B826).
ENTER_SETTLE = {'codex': 0}
# How long a paste may take to show in the input box. An idle Claude draws it in about 0.05 s, but Claude 2.1.357 took
# 1.4 s just after /restart on a loaded machine (23 Dec 2026). The wait ends as soon as the box shows any text.
PASTE_BUDGET = 4
# Claude shows "Pasting…" and an empty box while it reads pictures: 2.8 s for a 5.7 MB PNG (2.1.357, B1629).
PICTURE_PASTE_BUDGET = 6
CODEX_LIVE_WAIT = 4  # A picture waits this long, before the paste, for Codex's startup to end (B1684).
CODEX_LIVE_RESERVE = 2  # This much of SEND_BUDGET stays for the paste and its checks after that wait.
# The transcript check after Enter gets what is left of this, counted from the start of the send, so that the answer
# reaches the chat before its 10 s request timeout (ui/src/api.ts).
SEND_BUDGET = 8.5
# How long Tether watches Claude's box after Enter while a stashed draft waits, before it asks the transcript (B1049).
STASH_ENTER_WAIT = 3


def _claude_stash_waits(footer_rows):
    """True when Claude's footer says that a stashed draft waits (2.1.358, B1690). Claude brings it back after the next
    submit, also a stash that the user made or that a restarted Tether left behind. The label shows on or under the
    mode row, never in a "/" or "@" menu or a status line above it. Below 20 columns it wraps into a row that ends in
    "draft" and the next one, "stashed" (B1778). A yes also lets a screen change confirm the send (stash_came_back)."""
    rows = [OSC.sub('', row).rstrip() for row in footer_rows]
    mode = next((index for index, row in enumerate(rows) if row.lstrip().startswith(('⏵', '⏸'))), None)
    if mode is None:
        return False
    rows = rows[mode:]
    return any(re.search(r'(?:^|\s)draft stashed$', row) for row in rows) or any(
        re.search(r'(?:^|\s)draft$', row) and re.search(r'(?:^|\s)stashed$', below) for row, below in zip(rows, rows[1:]))


def _claude_stash_gone(footer_rows):
    """True when Claude's mode row is on screen and no stash is named under the box (2.1.358, B1771). The label stays
    beside every notice, so a label that showed before Enter and is gone after it means Claude brought the stash back.
    Claude's own "draft restored" notice can wait seconds behind another notice. A "/" or "@" menu replaces the footer,
    so it has no mode row. Below 20 columns the label wraps ("· draft", "stashed"), so any "stash" counts (live)."""
    rows = [OSC.sub('', row).strip() for row in footer_rows]
    return any(row.startswith(('⏵', '⏸')) for row in rows) and not any('stash' in row for row in rows)


# Agents whose input box is polled around Enter (live-tested in B826). Antigravity slash commands keep the fixed
# waits and read once before and after each Enter (antigravity_command_submit).
ENTER_POLL = ('claude', 'codex')


def _note_unsent(exc, entry, run):
    """After an Antigravity paste and before Enter, say whether Tether's text stayed in the box. No key is sent:
    Tether cannot prove which draft is there (B1038). The note goes on `unsent_note` and, for a plain message,
    at the end of the error text, so the chat, the work board and review_send all show it."""
    if hasattr(exc, 'unsent_note'):
        return
    try:
        verify(entry, run)
        note = UNSENT_KEPT if any(prompt_draft(entry, run, busy_ok=True)) else ''
    except (RuntimeError, OSError, subprocess.SubprocessError):
        note = UNSENT_UNCHECKED
    exc.unsent_note = note
    if note and not isinstance(exc, (OSError, subprocess.SubprocessError)) and len(exc.args) == 1 \
            and isinstance(exc.args[0], str):
        exc.args = (f'{exc.args[0]} {note}',)


_CLAUDE_PASTE_WRAPPER = re.compile(
    r'\n*<pasted_content id="([a-f0-9]+)">\n(.*)\n</pasted_content id="\1">\n*', re.DOTALL)


def _transcript_prompt(agent, record):
    from injected_prompts import codex_parts
    from agents import person_prompt
    from notification_priority import claude_background, text_content

    if agent == 'codex':
        if record.get('type') == 'event_msg':
            payload = record.get('payload')
            if isinstance(payload, dict) and payload.get('type') == 'user_message':
                return text_content(payload.get('message')) or None
        parts = list(codex_parts(record))
        return '\n'.join(parts) if parts else None
    if not person_prompt(record) or not _claude_person_source(record):
        return None
    if record['type'] == 'attachment':
        text = text_content(record['attachment']['prompt'])
    else:
        if record['message'].get('role') != 'user':
            return None
        text = text_content(record['message']['content'])
    if not text or claude_background(record, text):
        return None
    return text


def _claude_person_source(record):
    """False for a Claude record that the person did not send, whatever its text: an automatic compact summary,
    a scheduled task, a peer/background origin, humanTurn=False, or a system/hook injection.
    Applies to top-level records and nested queued_command attachment payloads alike."""
    from notification_priority import claude_background
    if (record.get('isSidechain') or record.get('isMeta') or record.get('isCompactSummary')
            or record.get('isAutoCompactSummary') or record.get('scheduledTaskId')
            or claude_background(record, '')):
        return False
    scopes = [record]
    if record.get('type') == 'attachment' and isinstance(record.get('attachment'), dict):
        scopes.append(record['attachment'])
    for scope in scopes:
        origin = scope.get('origin')
        if origin is not None and not (isinstance(origin, dict) and origin.get('kind') == 'human'):
            return False
        turn_origin = scope.get('turnOrigin')
        if turn_origin is not None and turn_origin != 'human':
            return False
        human_turn = scope.get('humanTurn')
        if human_turn is not None and human_turn is not True:
            return False
        if scope is not record and claude_background(scope, ''):
            return False
    return True


def _claude_shell_input(record):
    """The typed "!" command of a Claude 2.1.340 shell-mode record: "!" plus the text inside <bash-input>.
    The record must pass the same source checks as a typed prompt."""
    message = record.get('message') if record.get('type') == 'user' else None
    content = message.get('content') if isinstance(message, dict) and message.get('role') == 'user' else None
    if (isinstance(content, str) and content.startswith('<bash-input>') and content.endswith('</bash-input>')
            and _claude_person_source(record)):
        return '!' + content[len('<bash-input>'):-len('</bash-input>')]
    return None


def _claude_queue_enqueue(record):
    """The queued prompt text of a Claude queue-operation enqueue, or None for background/non-human notices (B1079)."""
    from notification_priority import claude_background
    if (record.get('type') != 'queue-operation' or record.get('operation') != 'enqueue'
            or not _claude_person_source(record)):
        return None
    text = record.get('content')
    if not isinstance(text, str) or not text or claude_background(record, text):
        return None
    return text


def _claude_command_input(record):
    """The slash command that a Claude record says ran, as typed ("/model opus"), or None."""
    from agents import COMMAND

    if not isinstance(record, dict):
        return None
    if record.get('type') == 'user':  # /compact, /model opus and skills
        body = record.get('message')
        if not isinstance(body, dict) or body.get('role') != 'user':
            return None
    elif record.get('type') == 'system' and record.get('subtype') == 'local_command':  # /restart, /context
        body = record
    else:
        return None
    content = body.get('content')
    # A skill's record starts with <command-message>, other commands with <command-name>.
    if (not isinstance(content, str) or not content.lstrip().startswith(('<command-name>', '<command-message>'))
            or not _claude_person_source(record)):
        return None
    match = COMMAND.search(content)
    return f'{match[1]} {match[2] or ""}'.strip() if match else None


def _codex_history_mark():
    """Where Codex's prompt history ends now, or None when Tether cannot read it."""
    try:
        info = os.stat(paths.CODEX / 'history.jsonl')
    except FileNotFoundError:
        return {'file': None, 'offset': 0}
    except OSError:
        return None
    return {'file': [info.st_dev, info.st_ino], 'offset': info.st_size} if stat.S_ISREG(info.st_mode) else None


def _codex_history_has(entry, message, mark):
    """True when Codex wrote this exact prompt for this conversation to its history after `mark`. Codex does that as it
    takes the prompt. The transcript gets a prompt for a running turn only after the next tool call (B1680)."""
    try:
        with os.fdopen(os.open(paths.CODEX / 'history.jsonl', os.O_RDONLY | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or mark['file'] not in (None, [info.st_dev, info.st_ino])
                    or info.st_size < mark['offset']):
                return False
            stream.seek(mark['offset'])
            lines = stream.read().split(b'\n')[:-1]  # The last part is empty or not complete yet.
    except OSError:
        return False
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if (isinstance(record, dict) and entry.get('thread') and record.get('session_id') == entry['thread']
                and record.get('text') == message.strip()):
            return True
    return False


def _codex_queued_copies(entry, message, run):
    """How many entries of Codex's queue preview show this message or its start. None: the queue could not be read."""
    import codex_queue

    try:
        styled, width = capture_with_width(entry, run)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    entries = codex_queue.parse(ANSI_SGR.sub('', styled), width) if width else None
    if entries is None:
        return None
    text = ''.join(message.split())
    copies = 0
    for item in entries:
        shown = ''.join(item.get('prefix', item['text']).split())
        copies += bool(shown) and (text.startswith(shown) if item['partial'] else text == shown)
    return copies


def _codex_holds(entry, message, run, queued_before):
    """What to say when Codex visibly still holds an unconfirmed message, or None. The preview cuts a long message, so
    this never proves the delivery (B1680)."""
    try:
        box = prompt_draft(entry, run, _startup=True)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    if any(box):
        return DeliveryUncertain.STARTUP_MESSAGE if getattr(box, 'starting', False) else None
    if queued_before is not None and (_codex_queued_copies(entry, message, run) or 0) > queued_before:
        return DeliveryUncertain.QUEUED_MESSAGE
    return None


CLAUDE_PLAN = re.compile(r'/plan\s+(\S.*)', re.DOTALL)


def _confirm_transcript(entry, message, anchor, *, allow_queue=False, budget=5, history=None,
                        accepted=None):
    """Require a new user prompt in this pane's transcript within the post-Enter budget. history: a _codex_history_mark
    from before Enter, when Codex's own prompt history can prove it too. accepted: reads the screen for proof that the
    agent took the message. It returns None like an empty box does, because it cannot tell "queued"."""
    from history import records
    from injected_prompts import timestamp_ms

    if anchor is None or (entry['agent'] == 'claude' and not entry.get('thread')):
        raise DeliveryUncertain()
    path = entry['transcript']
    # Codex's composer trims outer whitespace after it expands the paste placeholder.
    # Claude replaces each tab with four ASCII spaces in both inline and pasted prompts (live 2.1.346).
    expected = (message.strip() if entry['agent'] == 'codex'
                else message.replace('\t', '    ') if entry['agent'] == 'claude'
                else message)
    # Where /plan opens a sidebar, Claude records "/plan TEXT" as the prompt "Plan: TEXT" (live 2.1.358, B1558).
    plan = CLAUDE_PLAN.fullmatch(expected.strip()) if entry['agent'] == 'claude' else None
    identity, offset = anchor['file'], anchor['offset']
    boundary = offset == 0
    deadline = time.monotonic() + budget
    while True:
        if history is not None and _codex_history_has(entry, message, history):
            return 'submitted'
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as stream:
                info = os.fstat(stream.fileno())
                opened = [info.st_dev, info.st_ino]
                if not stat.S_ISREG(info.st_mode) or (identity is not None and opened != identity) or info.st_size < offset:
                    raise DeliveryUncertain()
                identity = opened
                if not boundary:
                    stream.seek(offset - 1)
                    boundary = stream.read(1) == b'\n'
                    if not boundary:  # Finish skipping any record that began before Enter.
                        tail = stream.readline(info.st_size - offset)
                        offset += len(tail)
                        boundary = tail.endswith(b'\n')
                if boundary:
                    for position, record, complete, length in records(stream, offset, info.st_size):
                        if not complete:
                            break
                        offset = position + length
                        stamp = timestamp_ms(record.get('timestamp')) if isinstance(record, dict) else None
                        if stamp is not None and stamp >= anchor['at']:
                            if entry['agent'] == 'claude' and record.get('sessionId') != entry['thread']:
                                continue
                            if entry['agent'] == 'claude' and message.startswith('/'):
                                command = _claude_command_input(record)
                                if command is not None:
                                    if command.split() == message.split():
                                        return 'submitted'
                                    continue
                            queued = False
                            text = None
                            if allow_queue and entry['agent'] == 'claude' and record.get('type') == 'queue-operation':
                                text = _claude_queue_enqueue(record)
                                queued = text is not None
                                # Claude queues a "!" command without its first "!" (live 2.1.358, B1627).
                                if (queued and message.startswith('!') and text.strip()
                                        and text.strip() in (message[1:].strip(), expected[1:].strip())):
                                    return 'queued'
                            else:
                                text = _transcript_prompt(entry['agent'], record)
                            if (text is None and not queued and entry['agent'] == 'claude'
                                    and message.startswith('!') and isinstance(record, dict)):
                                text = _claude_shell_input(record)  # Claude runs "!" drafts in its shell.
                            if text is not None:
                                # Claude trims blanks at the end of a typed prompt (live 2.1.358, B1389).
                                if (text in (message, expected) or plan and text == f'Plan: {plan[1]}'
                                        or entry['agent'] == 'claude' and text == expected.rstrip()):
                                    return 'queued' if queued else 'submitted'
                                if entry['agent'] == 'claude' and (wrapper := _CLAUDE_PASTE_WRAPPER.fullmatch(text)):
                                    if wrapper[2] in (message, expected):
                                        return 'queued' if queued else 'submitted'
                                if not queued:
                                    raise DeliveryUncertain()
        except FileNotFoundError:
            if identity is not None:
                raise DeliveryUncertain() from None
        if accepted is not None and accepted():
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DeliveryUncertain()
        time.sleep(min(.05, remaining))


def _confirm_new_codex(entry, message, at, run, budget):
    """Require this prompt in the conversation that a new Codex pane began with it (B1676). The pane had no transcript
    before Enter, so find it by the pane's own word, as verify_codex does: the rollout its process holds open, or its
    title. A folder or time guess never counts."""
    from agents import codex_recheck

    deadline = time.monotonic() + budget
    while True:
        try:
            fresh = codex_recheck(entry, run)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            fresh = None  # Codex may be writing its index; the next read can succeed.
        if (fresh and fresh.get('codex_binding') in ('open', 'title') and not fresh.get('pending_conversation')
                and not fresh.get('codex_unresolved')):
            try:
                return _confirm_transcript(dict(entry, transcript=fresh['transcript']), message,
                                           {'at': at, 'offset': 0, 'file': None}, budget=0)
            except DeliveryUncertain:
                pass  # The prompt is not written yet, or the index does not have the new conversation yet.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DeliveryUncertain()
        time.sleep(min(.2, remaining))


def submit(entry, message, run=subprocess.run, *, proof=None, hold=None, expected_restore=None, idle_only=False):
    """Send a verified draft and record positive delivery evidence in proof when requested."""
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        import agy_acp
        with hold() if hold is not None else nullcontext():
            try:
                return agy_acp.send_prompt(entry, message, proof=proof, idle_only=idle_only, run=run)
            except agy_acp.HostStale as exc:
                raise ConversationChanged(str(exc)) from exc
            except agy_acp.PromptUncertain as exc:
                raise DeliveryUncertain(DeliveryUncertain.HOST_MESSAGE) from exc
    # Codex removes every control character but newline and tab from a paste (sanitize_user_text), and a terminal
    # draws none, so no draft check could show that one is gone (Codex review r1 of B1358): refuse C1 as well as C0.
    if any(unicodedata.category(c) == 'Cc' and c not in '\n\t' for c in message):
        raise RuntimeError('The message contains terminal control characters.')
    agent = entry['agent']
    from injected_prompts import anchor as transcript_anchor

    if agent != 'claude':
        expected_restore = None
    agy_prompt = agent == 'antigravity' and not re.match(r'^/[\w.:-]+(?:\s|$)', message.lstrip())
    parts = [agy_paste_text(message) if agy_prompt else message]
    if agent == 'antigravity' and not agy_prompt:
        command_name = message.lstrip().split()[0][1:].lower()
        if refusal := AGY_REFUSED_COMMANDS.get(command_name):
            raise DraftError(refusal)
    if agent == 'antigravity' and not agy_prompt and not antigravity_command_checkable(message):
        raise DraftError(AGY_UNCHECKABLE)
    if agent == 'antigravity' and not agy_prompt and message[:1].isspace():
        raise DraftError(AGY_LEADING_SPACE)
    if agent == 'codex' and message.startswith('!') and (refusal := _codex_shell_refusal(message)):
        raise DraftError(refusal)
    version = (_agent_version(entry) or '').removeprefix('v') if agent in ENTER_POLL else ''
    unchecked = version if agent == 'codex' and version not in CODEX_EXACT_WRAP_VERSIONS else None
    typed = message  # The text that the input box must show.
    if agent == 'codex':
        # Codex adds the space after a picture's label itself. An unchecked version gets the message as it is.
        if unchecked is None and not _uploaded_pictures(message):
            typed = codex_paste_text(message)
        parts = [typed]
        # Codex can consume a whole paste as an image. Give each upload its own paste and keep the prose separate.
        image = rf'(?<!\S)({_uploaded_image()})(?=\s|$)'
        if message.startswith('!'):
            image = r'(?!)'  # An upload path in a shell command stays text: the whole paste is no path.
        elif unchecked is None or _uploaded_pictures(message):
            parts = _codex_picture_parts(typed)
        elif len(separated := re.split(image, typed)) > 1:
            parts = [part for part in separated if part]
    draft_entry = dict(entry, agent_version=version) if agent == 'codex' and unchecked is None else entry
    if agent == 'codex':
        draft_entry = dict(draft_entry, codex_follow_latest=True)  # Only a send moves the user's view (B1786).
    same_stash = expected_restore == message
    if same_stash:
        expected_restore = None
    buffer = 'tmux-mobile-' + uuid.uuid4().hex
    buffer_pending = False
    # B1038: a failure after the paste and before Enter can leave our text in the Antigravity input.
    pasted = entered = False

    def confirmed(delivery=None):
        if proof is not None:
            proof['delivered'] = True
        return delivery

    send_by = time.monotonic() + SEND_BUDGET

    new_codex = agent == 'codex' and bool(entry.get('pending_conversation'))

    label_waited, entered_box = False, None

    def stash_came_back():
        """Claude brings a stashed draft back only after a submit, or after Ctrl+S in an empty box. Its transcript
        record waits for the prompt hooks and can miss the send budget, so this is the earlier proof (B1732): the
        stash label left the footer, and the box holds neither what Enter was pressed on nor the message."""
        try:
            draft = prompt_draft(entry, run, verified_box=True, _size_retry=False)  # A poll never resizes the pane.
            if not (draft.complete and any(draft) and draft.stash_gone
                    and not _pending_draft(draft, typed)
                    # Rows without their wrapping: a resize moves a collapsed paste or picture label, not its text.
                    and ''.join(draft).replace(' ', '') != ''.join(entered_box).replace(' ', '')):
                return False
            verify(entry, run)
            return not _typed_in_pane(entry, run, typed_since)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            return False  # No box or no answer proves nothing; the transcript still can.

    def box_emptied():
        """After Enter on "/plan TEXT", Claude shows "Plan: TEXT" in the box for about 0.6 s and then empties it. The
        prompt hooks can hold its record for longer than the send budget (live 2.1.358, B1558)."""
        try:
            draft = prompt_draft(entry, run, verified_box=True, _size_retry=False)
            if not draft.complete or any(draft):
                return False
            verify(entry, run)
            return not _typed_in_pane(entry, run, typed_since)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            return False

    def confirm(**options):
        if label_waited:  # Without a stash before Enter, other text in the box proves nothing.
            options['accepted'] = stash_came_back
        budget = max(.5, min(5, send_by - time.monotonic()))
        try:
            if new_codex:
                # Codex can hold the message for its startup, so use the whole send budget (B1364).
                return _confirm_new_codex(entry, recorded, entered_at, run, max(.5, send_by - time.monotonic()))
            return _confirm_transcript(entry, recorded, anchor, budget=budget, history=history, **options)
        except DeliveryUncertain:
            if agent == 'codex' and (held := _codex_holds(dict(draft_entry, codex_follow_latest=False), recorded, run,
                                                          queued_before)):
                raise DeliveryUncertain(held) from None
            raise

    recorded = message  # The text that the transcript must show.
    typed_since = int(time.time())  # whole seconds, like #{client_activity}: a key in this second counts as typed
    # Codex draws a label for each picture that it attaches. A path in the box means that it attached none (B1684).
    codex_pictures = re.findall(image, typed) if agent == 'codex' else []
    # The box shows labels for these messages. A Codex "/command" with a picture is left for the user to review.
    with_pictures = agent in ENTER_POLL and _uploaded_pictures(message) > 0 or (
        bool(codex_pictures) and unchecked is None and codex_menu_text(message) != 'command')
    pictures = None  # the labels in the box, once two reads show the same ones
    hidden_candidate = with_pictures or agent == 'claude' and _paste_too_long(agent, version, message, parts)
    pictures_by = time.monotonic() + PICTURE_PASTE_BUDGET if with_pictures else 0

    def live_codex_box(empty):
        """Wait, before anything is typed, until Codex shows the box that can attach pictures (B1684)."""
        live_by = min(time.monotonic() + CODEX_LIVE_WAIT, send_by - CODEX_LIVE_RESERVE)
        started = False
        while True:
            failed = None
            if empty is not None:
                _refuse_draft(empty)
                startup = getattr(empty, 'codex_startup', False)
                started = started or startup
                if not getattr(empty, 'complete', True):
                    failed = _unverified_restart_prompt(draft_entry, action='use the draft')
                elif startup is False or startup is None and not started:
                    return empty  # A startup box that lost its footer in a redraw is still a startup box.
            else:
                failed = unread
            if time.monotonic() >= live_by:
                raise failed or CodexStarting(picture=version)
            time.sleep(.05)
            verify(entry, run)
            try:
                empty = prompt_draft(draft_entry, run, _size_retry=False, _known_box=True)
            except (_PickerOpen, CodexStarting):
                raise
            except RuntimeError as exc:  # Codex may be redrawing the screen.
                empty, unread = None, exc

    def refuse_plain_picture(draft):
        shown = ''.join(draft)  # A long path can scroll, so look for its file name.
        if any(os.path.basename(path) in shown for path in codex_pictures):
            raise DraftUnverified(plain_picture=True)

    def codex_shows(count):
        """Wait for Codex to draw the first `count` parts, one label for each picture. The hint row can be blank."""
        menu = with_pictures and codex_send_menu(_codex_picture_text(parts[:count]))
        while True:
            last = not with_pictures or time.monotonic() >= pictures_by
            try:
                draft = prompt_draft(draft_entry, run, verified_box=True, _blank_hint=menu)
                if _codex_parts_shown(draft, parts[:count], image):
                    return True
                if last:
                    refuse_plain_picture(draft)
            except RuntimeError:  # Codex may be redrawing the box.
                if last:
                    raise
            if last:
                return False
            time.sleep(.02)

    # Codex puts an unknown command back in the box, so a second Enter would run it again (B1674).
    codex_command = agent == 'codex' and codex_menu_text(message) == 'command'
    cells = queued_before = None
    stash_waits = expected_restore is not None
    tmux_run = run

    def after_enter(budget):
        def read():
            return wait_for_draft(draft_entry, run, present=False, budget=budget,
                                  submitted=typed, expected_restore=expected_restore, pictures=pictures,
                                  blank_hint=blank_hint, startup_by=startup_by)
        try:
            return read()
        except RuntimeError:
            # While Codex draws, its copy can miss the last output. The box then shows a leftover (B1812).
            if cells is None or not codex_cells.repaint(entry['id'], tmux_run):
                raise
            return read()

    if agent == 'codex' and unchecked is None and (cells := codex_cells.take(entry['id'], run)):
        run = cells.run  # tmux can still show a character of the last emoji message in the box (B1689).
    try:
        for index, part in enumerate(parts):
            buffer_pending = True
            run([paths.TMUX, 'load-buffer', '-b', buffer, '-'], input=part.encode(), check=True, capture_output=True, timeout=5)
            verify(entry, run, leave_copy_mode=not index)
            if not index:
                empty = empty_prompt(draft_entry, run, **({'busy_ok': True} if agy_prompt and not idle_only else {}))
                if unchecked is not None and _codex_unchecked_refusal(empty, typed, parts):
                    raise DraftUnverified(unchecked=unchecked, pasted=False)
                # From the empty box, before the paste: a slash command's menu covers Claude's footer.
                stash_waits = stash_waits or getattr(empty, 'stash_waits', False)
                label_waited = getattr(empty, 'stash_waits', False)
                if codex_pictures:
                    empty = live_codex_box(empty)
                    if with_pictures:
                        pictures_by = min(time.monotonic() + PICTURE_PASTE_BUDGET, send_by)
                if agent == 'codex':
                    draft_entry = dict(draft_entry, codex_idle_status=getattr(empty, 'codex_status', None))
                if (agent == 'codex' and unchecked is None and codex_cells.needed(typed)
                        and (cells is None or cells.grid is None or cells.grid.lost)):
                    # tmux can show other characters around an emoji, so read what Codex draws from here (B1677).
                    if cells is not None:
                        cells.close()  # The kept copy no longer knows the screen: tmux allows one copy.
                    cells = codex_cells.Cells(entry['id'], tmux_run)
                    run = cells.run
                if agent == 'codex' and not codex_pictures:
                    # Counted while the box is empty: next to a draft, Codex can hide the hint row (B1669).
                    queued_before = _codex_queued_copies(entry, message, run)
                if codex_command:  # Counted while the box is empty: an open menu can hide an old notice.
                    unknown_before = _codex_unknown_notices(capture(entry, run), message)
                if hidden_candidate:
                    # Seed TYPED_STAMP without overwriting any existing stamp so a collapsed paste requires positive
                    # proof that the activity stamp exists and shows no intervening input before Enter.
                    if not re.fullmatch(r'%\d+', entry['id']):
                        raise DraftUnverified()
                    run([paths.TMUX, 'set-option', '-p', '-o', '-q', '-t', entry['id'], TYPED_STAMP, '0'],
                        check=True, capture_output=True, timeout=5)
            elif approval(capture(entry, run), agent=agent):
                raise DraftUnverified()
            elif agent == 'codex':
                # Each later paste rests on its own measured capture: the verified frame and the parts so far (B1323).
                try:
                    shown = codex_shows(index)
                except DraftUnverified:
                    raise
                except RuntimeError as exc:
                    raise DraftUnverified() from exc
                if not shown:
                    raise DraftUnverified()
            with hold() if index == 0 and hold is not None else nullcontext():
                try:
                    run([paths.TMUX, 'paste-buffer', '-p', '-d', '-b', buffer, '-t', entry['id']],
                        check=True, capture_output=True, timeout=5)
                except subprocess.TimeoutExpired:
                    pasted = True  # tmux may have taken the paste before timing out; the note reads the box.
                    if (sends := _pointer_sends.get()) is not None:
                        sends.add(('pasted', entry['id'], message))
                    raise
                buffer_pending = False
                pasted = True
                if (sends := _pointer_sends.get()) is not None:
                    sends.add(('pasted', entry['id'], message))
        verify(entry, run)
        sends = _pointer_sends.get()
        if sends is None:
            sends = set()  # not a pointer send
        if agent == 'antigravity':
            if approval(capture(entry, run), agent=agent):
                raise RuntimeError('An approval appeared during delivery. Check Termius before retrying.')
            if not agy_prompt:
                sends.add(('entered', entry['id'], message))
                entered = True  # it presses Enter first: a later failure may follow a sent command
                return antigravity_command_submit(entry, message, run)
            delivery = antigravity_submit(entry, message, run, **({'idle_only': True} if idle_only else {}))
            if proof is not None:
                proof['delivered'] = True  # The native receipt or queue row confirmed delivery.
            return delivery
        empty_verified = getattr(empty, 'complete', True)
        if agent == 'codex' and with_pictures:
            try:
                codex_shows(len(parts))  # The checks below refuse a draft that never got there.
            except DraftUnverified:
                raise
            except RuntimeError as exc:
                raise DraftUnverified() from exc
        budget = PICTURE_PASTE_BUDGET if with_pictures else PASTE_BUDGET
        blank_hint = agent == 'codex' and codex_send_menu(message)
        startup_by = send_by if agent == 'codex' else None
        if agent == 'codex' and with_pictures:
            budget = max(0, pictures_by - time.monotonic())  # codex_shows used part of it.
        redraw_by = time.monotonic() + budget if agent == 'codex' and not with_pictures else None
        first_draft = wait_for_draft(draft_entry, run, present=True, budget=budget,
                                     allow_scrolled=empty_verified, blank_hint=blank_hint)
        # Codex can draw the rows of a tall draft first and the ↑ that marks the hidden ones later (B1685, over 0.5 s live
        # on 0.180.0). Until then the draft reads as other text, so it gets the rest of the budget.
        while (redraw_by is not None and not _pending_draft(first_draft, typed)
               and not _long_draft(agent, first_draft, typed) and (left := redraw_by - time.monotonic()) > 0):
            time.sleep(min(.05, left))
            first_draft = wait_for_draft(draft_entry, run, present=True, budget=max(0, redraw_by - time.monotonic()),
                                         allow_scrolled=empty_verified, blank_hint=blank_hint)
        current = first_draft
        settle = ENTER_SETTLE.get(agent, .2)
        if settle:
            time.sleep(settle)
            verify(entry, run)
        first_placeholder = _claude_placeholder_number(first_draft, message) if agent == 'claude' else None
        first_pictures = _picture_labels(agent, first_draft, typed) if with_pictures and empty_verified else None
        # The agent can swallow an Enter that arrives right behind a bracketed paste, leaving the
        # message sitting in the input box. Give it the old .3 + .2 seconds before retrying.
        enter_attempted = False
        anchor = history = None
        attempt, starting = 0, False
        try:
            while True:
                if starting:  # Seen under hold(), which must stay short, so the wait is here (B1364).
                    if not any(wait_for_draft(draft_entry, run, present=False, budget=.3, submitted=typed,
                                              pictures=pictures, blank_hint=blank_hint, startup_by=startup_by)):
                        return confirmed()
                    verify(entry, run)
                held_entry = draft_entry
                if hold is not None and agent == 'codex':
                    # hold() must stay short, so the view returns to the latest row before it (B1786).
                    _codex_follow_latest(draft_entry, run, lambda: (*capture_with_width(entry, run), None))
                    held_entry = dict(draft_entry, codex_follow_latest=False)
                with hold() if hold is not None else nullcontext():
                    # SEND_LOCK covers Tether terminal writers, and B555 also holds the ask here.
                    # A terminal keystroke can still land between the final capture and Enter.
                    # Labels hide which files they stand for, so they always need this second read (B1631).
                    if attempt or settle or hold is not None or first_pictures:
                        current = wait_for_draft(held_entry, run, present=not attempt, budget=0,
                                                 submitted=typed if attempt else None, expected_restore=expected_restore,
                                                 allow_scrolled=empty_verified and not attempt, pictures=pictures,
                                                 blank_hint=blank_hint, startup_by=startup_by if attempt else None)
                    if attempt and not any(current):
                        return confirmed()
                    if starting := getattr(current, 'starting', False):
                        continue  # Codex already took an Enter.
                    # 2026-12-04, Mak's choice: a hidden long paste can go through after an empty box
                    # shows our paste shape. Use the transcript after Enter to confirm the full message.
                    full_draft = (not codex_pictures and getattr(current, 'complete', True)
                                  and _pending_draft(current, typed))
                    if not full_draft and first_pictures and _picture_labels(agent, current, typed) == first_pictures:
                        pictures = first_pictures
                        full_draft = True
                        # Claude and Codex 0.177.3 record the labels of pictures, not their paths.
                        recorded = pictures if agent == 'claude' else _codex_picture_text(parts)
                    if agent == 'claude':
                        current_placeholder = _claude_placeholder_number(current, message)
                        long_draft = (not full_draft and not attempt and empty_verified and len(parts) == 1
                                      and current_placeholder is not None and current_placeholder == first_placeholder)
                    else:
                        long_draft = (not full_draft and not attempt and empty_verified and len(parts) == 1
                                      and not codex_pictures and _long_draft(agent, current, typed)
                                      # The label of a long text beside a picture shows only its length (B1675).
                                      or pictures is not None and pictures != recorded)
                    if not full_draft and not long_draft:
                        if not attempt and getattr(current, 'complete', True) and any(current):
                            # A draft Tether could read shows other text: it refuses Enter (B1343 rule A).
                            sends.add(('unsent', entry['id'], message))
                        refuse_plain_picture(current)
                        raise DraftUnverified()
                    if agent in ENTER_POLL and _typed_in_pane(
                            entry, run, typed_since, require_stamp=bool(pictures) or agent == 'claude' and long_draft):
                        if not attempt:
                            sends.add(('unsent', entry['id'], message))
                        raise DraftUnverified(typed=True)
                    if full_draft and expected_restore is not None and _pending_draft(current, expected_restore):
                        # The stash draws the same screen, for example without a trailing space (B1389). After Enter
                        # the screen cannot tell a restored stash from an unsent message.
                        same_stash, expected_restore = True, None
                    # Keep the first anchor: an earlier Enter may already have sent the message.
                    if anchor is None and (long_draft or same_stash or agent == 'claude'):
                        try:
                            anchor = transcript_anchor(entry)
                        except OSError:
                            pass  # Without a transcript, Enter can still send the draft, but cannot confirm it.
                    if agent == 'codex' and long_draft and not attempt:
                        history = _codex_history_mark()
                    if not attempt:
                        entered_at = time.time_ns() // 1_000_000
                        label_waited = label_waited or getattr(current, 'stash_waits', False)
                        stash_waits = stash_waits or label_waited  # A label first seen here allows one Enter too.
                        entered_box = list(current)
                    enter_attempted = True  # send-keys can time out after tmux receives the key.
                    sends.add(('entered', entry['id'], message))
                    try:
                        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Enter'], check=True, capture_output=True, timeout=5)
                    except subprocess.TimeoutExpired:
                        if not (long_draft or same_stash):
                            raise
                        long_draft = True  # The transcript is the way to settle an ambiguous Enter.
                    except subprocess.CalledProcessError as refused:
                        if attempt or not _tmux_no_target(refused):
                            raise  # An earlier Enter may have sent the message, or tmux failed after the lookup.
                        # tmux found no pane to send to, so it sent no key (B1343 rule A).
                        enter_attempted = False
                        sends.discard(('entered', entry['id'], message))
                        sends.add(('unsent', entry['id'], message))
                        raise
                # A Codex "/command" leaves no prompt in the transcript, so only the empty box can show that a scrolled
                # one was taken (B1729). A collapsed paste hides all its text, so it still needs the transcript.
                if long_draft and not (codex_command and getattr(current, 'scrolled', False)):
                    if agent == 'claude':
                        return confirmed(confirm(allow_queue=True))
                    confirm()
                    return confirmed()
                patience = 2 if codex_command else .3
                if stash_waits:
                    # A slow Claude can still show the message it accepted, so give the box longer to change (B1049).
                    # This ends as soon as it does, in 0.3 to 0.6 s on Claude 2.1.358.
                    patience = max(.3, min(STASH_ENTER_WAIT, send_by - time.monotonic()))
                draft = after_enter(patience)
                if not any(draft):
                    return confirmed()
                if same_stash:
                    confirm()
                    return confirmed()
                if stash_waits:
                    # The box cannot tell a swallowed Enter from a slow Claude, and a second Enter would submit the
                    # draft that Claude restores (B1690). Only the transcript settles it.
                    return confirmed(confirm(allow_queue=True))
                if attempt == 3 or codex_command:
                    break
                verify(entry, run)
                draft = after_enter(.2)
                if not any(draft):
                    return confirmed()
                attempt += 1
            if not codex_command or _codex_unknown_notices(capture(entry, run), message) <= unknown_before:
                raise DeliveryUncertain()
        except Exception as exc:
            if enter_attempted and not isinstance(exc, DeliveryUncertain):
                if agent == 'claude':
                    # After Enter the box can be gone (/restart hides it for seconds) or show Claude's queue hint.
                    # A new transcript record of this exact message proves the delivery that the screen cannot.
                    # A collapsed paste hides its text, so there only the record counts.
                    plan = not long_draft and CLAUDE_PLAN.fullmatch(message.strip())
                    try:
                        return confirmed(confirm(allow_queue=True, accepted=box_emptied if plan else None))
                    except DeliveryUncertain:
                        pass
                raise DeliveryUncertain() from exc
            raise
        raise DraftError(f'Codex does not know the command {message.split()[0]}, so it did nothing. '
                         'The text is still in its input box.')
    except (DraftError, UnconfirmedDelivery):
        raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        if unchecked is not None and isinstance(exc, DraftUnverified) and exc.plain:
            raise DraftUnverified(unchecked=unchecked) from exc.__cause__  # The send log shows one cause.
        # After agy's Enter there is no note: a prompt's failure is DeliveryUnknown (UnconfirmedDelivery), and a
        # command (entered) may have run. Other failures read the box and report what is there, with no key (B1038).
        if agent == 'antigravity' and pasted and not entered:
            _note_unsent(exc, entry, run)
        raise
    finally:
        if cells is not None:
            if codex_cells.needed(typed):
                codex_cells.repaint(entry['id'], tmux_run)  # Else a leftover in the box reads as a draft (B1812).
            codex_cells.keep(cells, codex_cells.needed(typed))
        if buffer_pending:  # A send error is in flight: its error and unsent note must survive the cleanup.
            drop_buffer(buffer, run)


AGENT_TITLES = {'claude': 'Claude', 'codex': 'Codex'}


def rename_agent(entry, name, run=subprocess.run):
    """Send `/rename NAME` so the agent's own session name matches the Tether name. Claude and Codex both take the name inline.
    Only when the agent is idle with an empty input box. Returns '' when sent, else why it was skipped."""
    title = AGENT_TITLES.get(entry.get('agent'))
    if not title or not entry.get('writable'):
        return ''
    try:
        if live_status(entry, run)['state'] != 'Idle':
            return f'{title} is busy, so its own name did not change. Rename again when it is idle.'
        submit(entry, '/rename ' + ' '.join(name.split()), run)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return f'{title}\'s own name did not change: {exc}'
    return ''


class OpenTabToAnswer(RuntimeError):
    """A notification action Tether refuses on purpose: the service worker shows why and opens the tab (B967)."""


def respond_approval(entry, identifier, action=None, run=subprocess.run, choice=None, feedback=None, *, on_answer=None,
                     option_id=None, request_id=None, tool_call_id=None, instance=None):
    if isinstance(entry, dict) and entry.get('agent_channel') == 'acp':
        import agy_acp
        try:
            return agy_acp.answer_approval(
                entry, identifier, action, choice=choice, option_id=option_id,
                request_id=request_id, tool_call_id=tool_call_id, instance=instance,
                feedback=feedback, on_answer=on_answer, run=run)
        except agy_acp.HostStale as exc:
            raise AcpScreenWriteRefused(str(exc)) from exc
    claude = entry.get('agent') == 'claude'

    def capture_approval():
        if claude:
            stamp = screen_stamp(entry)
            try:
                screen = capture(entry, run, styled=True)
            except (OSError, subprocess.SubprocessError, RuntimeError):
                approval_identity.observe(entry, None)
                raise
            plain = prompt_actions.plain(screen)
            current = _bind_approval(entry, _claude_approval(plain))
            if screen_stamp(entry) != stamp:
                raise ScreenPromptChanged(entry)
            return plain, current
        pending = None
        try:
            screen = capture(entry, run)
            if base and not agy_cursor_moved(base['screen'], screen, base['rows'], base['footer']):
                raise RuntimeError(AGY_QUESTION_CHANGED + agy_note())
            # A Codex trust card is never a generic approval: Yes would grant folder trust (B1170 review r2).
            pending = None if trust_screen(entry, screen) else approval(screen, agent=entry['agent'])
            if entry['agent'] == 'antigravity' and not asked['note']:
                # The first agy question seen names the version of every later refusal (B1415 r1 #6).
                note = agy_screen_note(entry, prompt_actions.plain(screen))
                asked['note'] = note if note != agy_screen_changed(entry) else None
            if pending and (pending['_agy_run_question'] or pending.get('_agy_mcp') or pending.get('_agy_run')):
                pending = agy_confirm_command(entry, pending)
        finally:
            instance = approval_identity.observe(entry, pending['id'] if pending else None,
                                                 anchored=not (pending or {}).get('_trust'))
        if pending and entry['agent'] == 'antigravity':
            # B1391 r1 #1, r2 #1, B1415 r1 #2: the process, lock, transcript and identity reads above take time, and
            # the cursor or the request can change meanwhile. So on every agy approval, folder trust too, this capture
            # comes after all of them, and the caller sends its key right after it: the screen must be exactly the
            # one those reads checked.
            again = capture(entry, run)
            if base and not agy_cursor_moved(base['screen'], again, base['rows'], base['footer']):
                raise RuntimeError(AGY_QUESTION_CHANGED + agy_note())
            if again != screen:
                raise AgyQuestionMoved('The Antigravity question changed while Tether checked it. Review it again.'
                                       + agy_note())
        seen['screen'] = screen
        return screen, dict(pending, id=instance) if pending else None

    # B1391 r1 #7, B1360, B1415 r1 #6: every refusal on an agy pane names a version: the one Tether checked the
    # question on when a question showed (agy_screen_note), else the screen note.
    asked = {'note': None}
    # B1360 r3 #2, B1415 r1 #4: once the first look verifies an agy approval, every later capture must be that screen,
    # with the cursor mark only on a row between the start row and the target row (agy_cursor_moved).
    base, seen = {}, {}

    def agy_note():
        return asked['note'] or agy_screen_changed(entry)

    def look(error, *, selected=None, key=None, same_as=None):
        _, current = capture_approval()
        if (not current or current['id'] != identifier or claude and not current['actionable']
                or selected is not None and current['_selected'] != selected
                # Before a key: the id leaves out the row marks and the footer, so the fresh screen must also pass the
                # checks the first read passed and answer with the same rows (B967 review 4).
                or same_as is not None and (not current['actionable'] or any(
                    current.get(field) != same_as.get(field)
                    for field in ('_once', '_reject', '_agy_command', '_agy_chooser', '_agy_short', '_agy_mcp',
                                  '_agy_mcp_tool', '_agy_denied', '_agy_run')))
                or claude and key is not None and key not in current['_keys']):
            if claude:
                raise ScreenPromptChanged(entry)
            if entry['agent'] == 'antigravity':
                # The chooser was answered, changed, or a renamed row hides it (B967): the note names the version.
                raise RuntimeError(error + agy_note())
            raise RuntimeError(error)
        return current

    def press(key, *, selected=None):
        with ask_bridge.screen_reply(entry):
            verify(entry, run)
            error = ('Could not confirm the selected approval choice. Review it in Termius.' if key == 'Enter'
                     else 'The approval changed. Review it again.')
            look(error, selected=selected, key=key, same_as=pending)
            try:
                run([paths.TMUX, 'send-keys', '-t', entry['id'], key], check=True, capture_output=True, timeout=5)
            finally:
                if key == 'Enter':
                    approval_identity.answered(entry)  # The key may reach the pane even if the send times out.

    if choice is None and action not in ('approve', 'reject'):
        raise ValueError('Invalid approval action.')
    if choice is None and action == 'reject' and entry.get('agent') == 'antigravity':
        # Only an older notification sends this: Antigravity notifications offer Approve and Open (B967). Refuse before
        # reading the screen, so no key reaches the pane; the app's Deny names its row (choice).
        raise OpenTabToAnswer('Deny from a notification is off for Antigravity. Open the tab to answer.')
    verify(entry, run)
    pending = look('The approval changed. Reload and review it again.')
    if not pending['actionable']:
        raise RuntimeError('The approval changed. Reload and review it again.'
                           + (agy_note() if entry['agent'] == 'antigravity' else ''))
    if choice is not None:
        if type(choice) is not int:
            raise ValueError('Choose one of the displayed approval options.')
        if choice not in pending['_numbers']:
            if claude:
                raise ScreenPromptChanged(entry)
            raise ValueError('Choose one of the displayed approval options.')
        target = pending['_numbers'].index(choice)
    else:
        target = pending['_once'] if action == 'approve' else pending['_reject']
    if pending.get('_agy_short') and (target is None or target not in (pending['_once'], pending['_reject'])):
        # No only: row 1 runs a command the card does not show whole
        raise RuntimeError(AGY_COMMAND_NOT_WHOLE + agy_note())
    if pending.get('_agy_run') and pending['_once'] is None and (target is None or target != pending['_reject']):
        raise RuntimeError(AGY_COMMAND_NOT_WHOLE + agy_note())
    if pending.get('_agy_mcp') and pending['_once'] is None and (target == 0 or target is None and action == 'approve'):
        # Row 1 waits for the transcript proof (r1 #1).
        raise RuntimeError(AGY_MCP_REFUSALS[pending['_agy_question']][1] + agy_note())
    if pending.get('_agy_mcp') and (target is None or target not in (pending['_once'], pending['_reject'])):
        raise RuntimeError(AGY_MCP_REFUSALS[pending['_agy_question']][0] + agy_note())
    if pending.get('_agy_denied') and (target is None or target not in (pending['_once'], pending['_reject'])):
        raise RuntimeError(AGY_DENIED_ROWS + agy_note())
    if target is None:
        if claude:
            raise ScreenPromptChanged(entry)
        if entry['agent'] == 'antigravity':
            option = 'one-time' if action == 'approve' else 'reject'
            raise RuntimeError(f'This approval has no {option} option Tether knows. Answer it in the app.'
                               + agy_note())
        raise RuntimeError('That approval choice is unavailable. Review it again.')
    if feedback is not None:
        if (entry.get('agent') != 'claude' or not plan_menu(pending)
                or not re.match(r'No,?\s+keep planning\b', pending['options'][target]['text'], re.I)):
            raise ValueError('Feedback requires the displayed Keep planning option.')
        if not isinstance(feedback, str) or not feedback.strip() or len(feedback) > 10000 or any(ord(c) < 32 and c not in '\n\t' or ord(c) == 127 for c in feedback):
            raise ValueError('Enter feedback without terminal control characters (up to 10000 characters).')
    delta = target - pending['_selected']
    expected = pending['_selected']
    if entry['agent'] == 'antigravity':
        # B1415 r1 #4: every agy approval, the 4-row and file choosers and folder trust too, takes B1360's rule.
        path = range(min(expected, target), max(expected, target) + 1)
        base.update(screen=seen['screen'], rows={pending['_agy_rows_at'][at] for at in path},
                    footer=agy_amend_footer(pending, seen['screen']))
    for _ in range(abs(delta)):
        # The cursor must still be where the card read it: from another row the arrows reach another answer
        # (Antigravity: B1391 r1 #1).
        press('Down' if delta > 0 else 'Up', selected=expected if claude or entry['agent'] == 'antigravity' else None)
        expected += 1 if delta > 0 else -1
        deadline = time.monotonic() + .5
        while True:
            try:
                current = look('The approval changed. Review it again.')
            except AgyQuestionMoved:
                # agy redraws the cursor a moment after the key (live, 1.5.30). Only a move of the cursor mark between
                # the path's rows gets here (agy_cursor_moved); any other change refuses (B1360 r3 #2). No key
                # follows this read: the next press() reads one still screen again before its key (B1360 r2).
                current = None
            if current and current['_selected'] == expected:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('Could not confirm the approval selection. Check Termius.'
                                   + (agy_note() if entry['agent'] == 'antigravity' else ''))
            time.sleep(.03)
    press('Enter', selected=target)
    if on_answer is not None:
        label = pending['options'][target]['text']
        if APPROVAL_REJECT.match(label) or (plan_menu(pending) and PLAN_MENU_OPTION.search(label)):
            on_answer('deny')
        elif re.match(r'(?:Yes|Trust|Allow|Approve|Proceed)\b', label, re.I):
            on_answer('approve')
    if feedback is not None:
        deadline = time.monotonic() + 2
        while True:
            verify(entry, run)
            screen, current = capture_approval()
            if not current and not menu_question(screen.splitlines()[-30:]):
                try:
                    empty_prompt(entry, run)
                    break
                except DraftError:
                    raise
                except RuntimeError:
                    pass
            if time.monotonic() >= deadline:
                raise RuntimeError('Keep planning was selected, but feedback was not sent. Check the terminal input and send your feedback again.')
            time.sleep(.05)
        submit(entry, feedback.strip(), run=run)


# The rows of tmux history that shell_prompt reads when the line at the cursor starts above the screen.
SHELL_LINE_HISTORY_ROWS = 200


def shell_prompt(entry, run=subprocess.run):
    if entry.get('agent') != 'shell':
        raise RuntimeError('An agent is already running in this pane.')
    if process_start(entry['pane_pid']) != entry['pane_start']:
        raise RuntimeError('This tmux pane changed. Reload its tab.')
    proc = Path(procinfo.ROOT)
    fields = procinfo.stat_fields(entry['pane_pid'], proc)
    if procinfo.comm(entry['pane_pid'], proc) not in ('bash', 'zsh', 'fish') or fields[2] != fields[5]:
        raise RuntimeError('Wait for the foreground program to finish before starting an agent.')
    state = run([paths.TMUX, 'display-message', '-p', '-t', entry['id'],
                 '#{pane_pid}\t#{pane_current_command}\t#{pane_in_mode}\t#{cursor_y}\t#{cursor_x}\t#{pane_width}\t#{history_size}'],
                check=True, capture_output=True, text=True, timeout=5).stdout.strip().split('\t')
    if len(state) != 7 or state[0] != str(entry['pane_pid']) or state[1] not in ('bash', 'zsh', 'fish') or state[2] != '0':
        raise RuntimeError('This pane is not at an idle shell prompt.')
    row, column, width, history = int(state[3]), int(state[4]), int(state[5]), int(state[6])

    def capture(above):
        # above: rows of tmux history to read above the screen; the read then ends at the cursor row.
        window = ['-S', str(-above), '-E', str(row)] if above else []
        lines = run([paths.TMUX, 'capture-pane', '-p', '-N', *window, '-t', entry['id']],
                    check=True, capture_output=True, text=True, timeout=5).stdout.splitlines()
        if above + row >= len(lines):
            # A prompt that fills the last row puts the cursor on a new, empty row that capture-pane drops.
            lines += [''] * (above + row + 1 - len(lines))
        start = above + row
        while start > 0 and len(lines[start - 1]) == width:
            start -= 1
        return lines, start

    lines, start = capture(0)
    if start == 0 and history:
        # B1362 review: in a short pane a long command pushes the start of its line into history.
        above = min(history, SHELL_LINE_HISTORY_ROWS)
        lines, start = capture(above)
        if start == 0 and history > above:
            raise RuntimeError('The shell line at the cursor is too long to read. Clear it before you try again.')
        row += above
    prefix = ''.join(lines[start:row])  # Keep spaces at wrap boundaries until the logical line is complete.
    if lines[row][column:].strip():
        return (prefix + lines[row]).rstrip()  # text after the cursor: a draft, which the caller refuses
    before = (prefix + lines[row][:column]).rstrip()
    if not before and row > 0:
        return lines[row - 1].rstrip()  # the prompt filled the row above and the cursor wrapped
    return before


def idle_shell_prompt(entry, run=subprocess.run):
    prompt = shell_prompt(entry, run)
    return prompt if re.search(r'[$#>%❯➜]$', prompt) else None


# Mak 2026-12-11 (1A): agent-started Antigravity tabs approve their own tool calls, but only inside agy's terminal
# sandbox, and only when Tether confirmed the sandbox loads (mode auto, B1285). Tabs a person starts keep Auto mode.
AGY_FULL_AUTO_FLAGS = ' --dangerously-skip-permissions --sandbox'

# B1362: agy asks "How's the CLI experience so far? [1] Good [2] Fine [3] Bad [0] Skip" under the chat, and the tab then
# waits on it. Tether tabs turn the survey off for the session only (agy --settings is never saved). agy refuses an
# unknown --settings key; this one is in agy since 1.1.11 at the latest (its changelog). agy_gemini.sh sets it too.
AGY_TAB_SETTINGS = {'showFeedbackSurvey': False}


def _merge_agy_settings_layers(*layers):
    merged = {}
    for layer in layers:
        if not layer:
            continue
        for key, value in layer.items():
            if key == 'trustedWorkspaces' and isinstance(value, list) and isinstance(merged.get(key), list):
                merged[key] = list(dict.fromkeys([*merged[key], *value]))
            else:
                merged[key] = value
    return merged


def agy_session_settings(*layers, **settings):
    """Merge Antigravity --settings layers into one dict so exactly ONE --settings reaches agy (B1366/B1427/B1428).

    Every Tether agy tab keeps AGY_TAB_SETTINGS (showFeedbackSurvey: False). trustedWorkspaces lists merge
    in order without duplicates; later layers override earlier scalar keys.
    """
    return _merge_agy_settings_layers(*layers, settings, AGY_TAB_SETTINGS)


def agy_settings_arg(*layers, **settings):
    """One ` --settings JSON` argument with the session settings of every Tether agy tab, plus layers/settings."""
    return f' --settings {shlex.quote(json.dumps(agy_session_settings(*layers, **settings), separators=(",", ":")))}'


def _sandbox_decision(credential, full_auto=False, checks=3, pause=.5):
    """Resolve agy's sandbox status through the single shared retry+log helper (B1311)."""
    return antigravity_provider.resolve_sandbox(
        credential, full_auto=full_auto, checks=checks, pause=pause, sleep=time.sleep,
    )


def _sandbox_mode(credential, full_auto=False, checks=3, pause=.5):
    """The sandbox mode for a launch. Every agy start re-checks a failed sandbox check before falling back to Default
    and logs each fallback reason to stderr (B1311)."""
    return _sandbox_decision(credential, full_auto, checks=checks, pause=pause)['mode']


_AGY_VALUE_FLAGS = frozenset({
    '-i', '--prompt-interactive',
    '-p', '--print', '--prompt',
    '-r', '--resume', '--conversation',
    '-m', '--add-dir', '--agent', '--effort', '--input-format',
    '--json-schema', '--log-file', '--mode', '--model',
    '--output-format', '--print-timeout', '--project',
})


def _split_agy_settings_args(arguments):
    """Scan caller Antigravity CLI arguments (respecting `--` and value-taking flags).

    Returns `(settings_entries, has_mode, remaining)` where each item in `settings_entries` is
    `(raw_value, consumed_tokens)` for a caller `--settings` flag and `remaining` omits them.
    """
    settings_entries = []
    has_mode = False
    remaining = []
    args = list(arguments)
    i = 0
    n = len(args)
    while i < n:
        arg = args[i]
        if arg == '--':
            remaining.extend(args[i:])
            break
        if arg in _AGY_VALUE_FLAGS:
            if arg == '--mode':
                has_mode = True
            remaining.append(arg)
            if i + 1 < n:
                remaining.append(args[i + 1])
                i += 2
            else:
                i += 1
            continue
        if arg.startswith('--mode='):
            has_mode = True
            remaining.append(arg)
            i += 1
            continue
        if arg == '--settings' or arg.startswith('--settings='):
            has_mode = True
            if arg == '--settings':
                if i + 1 >= n:
                    raise ValueError('Missing value for --settings.')
                raw = args[i + 1]
                consumed = (arg, raw)
                i += 2
            else:
                raw = arg.split('=', 1)[1]
                consumed = (arg,)
                i += 1
            settings_entries.append((raw, consumed))
            continue
        remaining.append(arg)
        i += 1
    return settings_entries, has_mode, tuple(remaining)


def _load_agy_settings_object(raw):
    """Parse an inline JSON object or a safe absolute, non-symlink, user-owned regular JSON file."""
    if raw.lstrip().startswith('{'):
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f'Invalid --settings value: {exc}') from exc
        if not isinstance(parsed, dict):
            raise ValueError('--settings must be a JSON object.')
        return parsed
    if not isinstance(raw, str) or not raw or '\0' in raw or not os.path.isabs(raw):
        raise ValueError('Settings file path must be absolute.')
    path = Path(raw)
    if '..' in path.parts or not path.name or path.parent == path:
        raise ValueError('Settings file path is unsafe.')
    import antigravity_trust
    try:
        dir_fd = antigravity_trust._open_dir_walk(path.parent)
    except antigravity_trust._Unsafe as exc:
        raise ValueError(f'Unsafe settings directory: {exc}') from exc
    if dir_fd is None:
        raise ValueError('Settings file directory does not exist.')
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
        try:
            fd = os.open(path.name, flags, dir_fd=dir_fd)
        except OSError as exc:
            raise ValueError(f'Cannot safely open settings file: {exc}') from exc
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Settings file is not a regular file.')
            if info.st_uid != os.geteuid():
                raise ValueError('Settings file is not owned by the current user.')
            raw_bytes = handle.read()
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass
    try:
        parsed = json.loads(raw_bytes.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f'Invalid --settings value: {exc}') from exc
    if not isinstance(parsed, dict):
        raise ValueError('--settings must be a JSON object.')
    return parsed


def _check_single_line_command(command):
    if any(ord(char) < 32 or ord(char) == 127 for char in command):
        # The paste must read back as one shell line; a newline or other control character would not.
        raise ValueError('The launch command must be one line without control characters.')


def antigravity_command(credential, *, mode=None, full_auto=False, settings=True, hooks_dir=None,
                        extra_settings=None, home=None, worktree_handle=None, agy_binary=None):
    """Build the Antigravity launch command bound to one explicit HOME, optional hooks --add-dir,
    optional pinned absolute agy binary (for project-derived worktree trust, B1436), and one
    merged --settings flag (B1366/B1427/B1428).

    `settings=False`: for Google/Vertex, the caller supplies its own --settings so Tether adds none;
    for GEMINI_KEY, Tether still passes explicit --tether-settings <json> (modelProvider + survey + any
    extra layers) and agy_gemini.sh merges any caller --settings flag into a single --settings.
    """
    if mode is None:
        mode = _sandbox_mode(credential, full_auto)
    if mode not in ('auto', 'default', 'preserve'):
        raise ValueError('Choose a supported Antigravity mode.')
    add_dir = f' --add-dir {shlex.quote(str(hooks_dir))}' if hooks_dir is not None else ''
    import antigravity_trust
    launch_home = home if home is not None else antigravity_trust.agy_home(credential)
    layers = [extra_settings] if extra_settings else []
    pinned_binary = agy_binary
    if pinned_binary is None and extra_settings is not None:
        pinned_binary = antigravity_trust.session_binary(extra_settings)
    if worktree_handle is not None:
        trust = antigravity_trust.session_settings(worktree_handle, credential=credential, home=launch_home)
        if trust:
            layers.append(trust)
            if pinned_binary is None:
                pinned_binary = antigravity_trust.session_binary(trust)
    if pinned_binary is not None:
        if (not isinstance(pinned_binary, str) or not os.path.isabs(pinned_binary)
                or '..' in Path(pinned_binary).parts
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in pinned_binary)):
            raise ValueError('Pinned Antigravity binary must be a clean absolute path.')
    if credential is None:
        launcher = shlex.quote(pinned_binary) if pinned_binary is not None else LAUNCHERS["antigravity"]
        command = f'HOME={shlex.quote(str(launch_home))} {launcher}'
    elif credential == antigravity_provider.VERTEX:
        bin_flag = f' --tether-agy-binary {shlex.quote(pinned_binary)}' if pinned_binary is not None else ''
        command = (f'TETHER_AGY_VERTEX_HOME={shlex.quote(str(launch_home))} '
                   f'python3 -I {shlex.quote(str(antigravity_provider.VERTEX_LAUNCHER))}{bin_flag}')
    elif credential == antigravity_provider.GEMINI_KEY:
        script = Path(__file__).with_name('agy_gemini.sh')
        import spend_guard
        merged = agy_session_settings(
            *layers,
            {'modelProvider': 'gemini'},
            {'agentMode': ''} if mode == 'default' else None,
        )
        # Always bind HOME and pass merged settings (and any pinned binary) as explicit CLI arguments
        # so agy_gemini.sh never reads settings or binary paths from the environment.
        bin_flag = f'--tether-agy-binary {shlex.quote(pinned_binary)} ' if pinned_binary is not None else ''
        command = (
            f'HOME={shlex.quote(str(launch_home))} '
            f'{spend_guard.LEDGER_ENV}={shlex.quote(str(spend_guard.gemini_ledger()))} '
            f'sh {shlex.quote(str(script))} {shlex.quote(str(antigravity_provider.KEY_FILE))} '
            f'{bin_flag}'
            f'--tether-settings {shlex.quote(json.dumps(merged, separators=(",", ":")))}'
        )
        return f'{command} --mode auto{AGY_FULL_AUTO_FLAGS if full_auto else ""}{add_dir}' if mode == 'auto' else command + add_dir
    else:
        raise ValueError('Choose a supported Antigravity credential.')
    if mode == 'auto':
        return f'{command} --mode auto{agy_settings_arg(*layers)}{AGY_FULL_AUTO_FLAGS if full_auto else ""}{add_dir}'
    if mode == 'default':
        return command + agy_settings_arg(*layers, agentMode='') + add_dir
    return (command + agy_settings_arg(*layers) if settings else command) + add_dir


def start_agent(entry, agent, run=subprocess.run, profile=None, *, arguments=(), credential=None,
                worktree_handle=None):
    """Type the agent's launch command at the pane's idle shell prompt. profile: a Codex profile (`codex -p foundry`); None = the plan."""
    import agy_hooks
    command = LAUNCHERS.get(agent)
    if not command:
        raise ValueError('Choose a supported agent.')
    if profile is not None:
        if agent != 'codex' or not PROFILE_NAME.fullmatch(profile):
            raise ValueError('Choose a supported Codex provider.')
        command += ' -p ' + profile
    agy_build = None
    agy_trust_wt = None
    agy_fallback_notice = None
    if agent == 'antigravity':
        if credential not in (None, antigravity_provider.VERTEX, antigravity_provider.GEMINI_KEY):
            raise ValueError('Choose a supported Antigravity credential.')
        # The user's --mode or --settings wins over Tether's mode. Merge caller --settings (JSON or file,
        # one or more flags) with worktree trust and Gemini provider settings through one helper so exactly
        # ONE --settings reaches agy; a single caller --settings without worktree trust on Google/Vertex
        # stays untouched so non-existent mock paths still pass through (B1362/B1366/B1427/B1428).
        orig_arguments = tuple(arguments)
        settings_entries, has_mode, stripped_args = _split_agy_settings_args(orig_arguments)
        agy_full_auto = False
        if has_mode:
            agy_mode = 'preserve'
        else:
            agy_full_auto = antigravity_provider.full_auto_enabled()
            sandbox = _sandbox_decision(credential, agy_full_auto)
            agy_mode = sandbox['mode']
            agy_fallback_notice = antigravity_provider.default_fallback_notice(sandbox)
        import antigravity_trust
        launch_home = antigravity_trust.agy_home(credential)
        trust = (antigravity_trust.session_settings(worktree_handle, credential=credential, home=launch_home)
                 if worktree_handle is not None else {})
        agy_trust_wt = trust['trustedWorkspaces'][0] if trust else None
        agy_trust_bin = antigravity_trust.session_binary(trust)

        caller_extra = None
        gemini_passthrough_args = stripped_args
        merge_for_non_gemini = len(settings_entries) >= 2 or (len(settings_entries) == 1 and bool(trust))
        if settings_entries and (credential == antigravity_provider.GEMINI_KEY or merge_for_non_gemini):
            try:
                parsed_layers = [_load_agy_settings_object(raw) for raw, _ in settings_entries]
            except ValueError:
                # Refuse relative, symlinked, foreign-owned, or unreadable caller settings files:
                # launch without session trust and pass caller settings through unchanged.
                trust = {}
                agy_trust_wt = None
                agy_trust_bin = None
                caller_extra = None
                gemini_passthrough_args = orig_arguments
            else:
                caller_extra = _merge_agy_settings_layers(*parsed_layers)
                gemini_passthrough_args = stripped_args

        def build_agy_command(trust_layer, *, hooks_dir=None):
            if credential == antigravity_provider.GEMINI_KEY:
                use_settings = True
                used_args = gemini_passthrough_args
                combined = _merge_agy_settings_layers(caller_extra, trust_layer) or None
            elif settings_entries and caller_extra is not None:
                use_settings = True
                used_args = stripped_args
                combined = _merge_agy_settings_layers(caller_extra, trust_layer) or None
            elif settings_entries:
                use_settings = False
                used_args = orig_arguments
                combined = None
            else:
                use_settings = True
                used_args = orig_arguments
                combined = trust_layer
            cmd = antigravity_command(
                credential, mode=agy_mode, full_auto=agy_full_auto, settings=use_settings,
                hooks_dir=hooks_dir, extra_settings=combined, home=launch_home,
                agy_binary=(agy_trust_bin if trust_layer else None),
            )
            if used_args:
                cmd += ' ' + shlex.join(used_args)
            return cmd

        agy_build = build_agy_command
        command = build_agy_command(trust or None)
    elif credential is not None:
        raise ValueError('Choose a supported Antigravity credential.')
    elif arguments:
        command += ' ' + shlex.join(arguments)
    _check_single_line_command(command)
    prompt = idle_shell_prompt(entry, run)
    if prompt is None:
        raise RuntimeError('There is terminal input or an unrecognized shell prompt. Clear it before starting an agent.')
    hooks_dir = None
    if agent == 'antigravity':
        hooks_dir = agy_hooks.prepare_launch(entry['id'], run=run, home=launch_home)
        if hooks_dir is not None:
            trust_layer = {'trustedWorkspaces': [agy_trust_wt]} if agy_trust_wt is not None else None
            candidate = agy_build(trust_layer, hooks_dir=hooks_dir)
            if any(ord(char) < 32 or ord(char) == 127 for char in candidate):
                agy_hooks._warn('agy_hooks: hooks path contains control characters; launching without hooks')
                agy_hooks.clear_launch(entry['id'], run=run)
                hooks_dir = None
            else:
                command = candidate
    if agy_trust_wt is not None:
        import antigravity_trust
        if not antigravity_trust.verify_worktree(worktree_handle, agy_trust_wt):
            command = agy_build(None, hooks_dir=hooks_dir)
            _check_single_line_command(command)
            agy_trust_wt = None
    buffer = 'tmux-mobile-launch-' + uuid.uuid4().hex
    buffer_pending = True
    try:
        run([paths.TMUX, 'load-buffer', '-b', buffer, '-'], input=command.encode(), check=True, capture_output=True, timeout=5)
        if shell_prompt(entry, run) != prompt:
            raise RuntimeError('The shell input changed. Try again after clearing its draft.')
        if agy_trust_wt is not None:
            import antigravity_trust
            if not antigravity_trust.verify_worktree(worktree_handle, agy_trust_wt):
                command = agy_build(None, hooks_dir=hooks_dir)
                _check_single_line_command(command)
                agy_trust_wt = None
                run([paths.TMUX, 'load-buffer', '-b', buffer, '-'], input=command.encode(), check=True, capture_output=True, timeout=5)
        run([paths.TMUX, 'paste-buffer', '-p', '-d', '-b', buffer, '-t', entry['id']], check=True, capture_output=True, timeout=5)
        buffer_pending = False
        deadline = time.monotonic() + 2
        while True:
            current = shell_prompt(entry, run)
            tail = current[len(prompt):].strip() if current.startswith(prompt) else current.strip()
            # zsh-autosuggestions can draw grey text after the pasted command (e.g. "claude --resume"); Enter runs only what was typed.
            if current == prompt + ' ' + command or current == prompt + command or tail == command or current.rstrip().endswith(command) or tail.startswith(command + ' '):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('Could not confirm the launch command. Check the terminal before retrying.')
            time.sleep(.05)
        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Enter'], check=True, capture_output=True, timeout=5)
    except BaseException:
        if hooks_dir is not None:
            agy_hooks.clear_launch(entry['id'], run=run)
        raise
    finally:
        if buffer_pending:
            drop_buffer(buffer, run)
    if agent == 'antigravity':
        if hooks_dir is not None:
            agy_hooks.bind_launch_process_soon(entry['id'], hooks_dir, run=run)
        if agy_fallback_notice:
            run([paths.TMUX, 'set-option', '-p', '-t', entry['id'], '@agy_launch_notice', agy_fallback_notice],
                check=False, capture_output=True, timeout=5)
        else:
            run([paths.TMUX, 'set-option', '-p', '-u', '-t', entry['id'], '@agy_launch_notice'],
                check=False, capture_output=True, timeout=5)
        run([paths.TMUX, 'set-option', '-p', '-u', '-t', entry['id'], '@agy_launch_notice_proc'],
            check=False, capture_output=True, timeout=5)
    elif agent != 'antigravity':
        agy_hooks.clear_launch(entry['id'], run=run, only_if_present=True)
    return agy_fallback_notice


def shell_snapshot(entry, run=subprocess.run):
    # -J joins lines the pane wrapped, so a long URL stays one line that the phone can open or copy.
    text = run([paths.TMUX, 'capture-pane', '-p', '-J', '-S', '-1000', '-t', entry['id']],
               check=True, capture_output=True, text=True, timeout=5).stdout.rstrip()
    return {'messages': [{'id': 'terminal', 'role': 'assistant', 'kind': 'terminal', 'text': text}],
            'thread': None, 'agent': 'shell', 'writable': True, 'session': entry['id'], 'usage': {}, 'busy': False}


def foreground_program(entry):
    """True when a program (gcloud auth, a y/n script) runs in front of the pane's shell and reads the keyboard."""
    if entry.get('agent') != 'shell' or process_start(entry['pane_pid']) != entry['pane_start']:
        return False
    try:
        return procinfo.foreground_differs(entry['pane_pid'], Path(procinfo.ROOT))
    except OSError:
        return False


def answer_program(entry, message, run=subprocess.run):
    """Type one line into the running program, then Enter: a verification code, a password prompt answer, "y"."""
    _refuse_acp_screen_write(entry)
    if '\n' in message.strip():
        raise RuntimeError('A program is running in this pane. Send one line at a time.')
    state = run([paths.TMUX, 'display-message', '-p', '-t', entry['id'], '#{pane_pid}\t#{pane_in_mode}'],
                check=True, capture_output=True, text=True, timeout=5).stdout.strip().split('\t')
    if state != [str(entry['pane_pid']), '0']:
        raise RuntimeError('The terminal is scrolled or changed. Check it, then send again.')
    run([paths.TMUX, 'send-keys', '-t', entry['id'], '-l', message.strip()], check=True, capture_output=True, timeout=5)
    run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Enter'], check=True, capture_output=True, timeout=5)


def shell_submit(entry, message, run=subprocess.run):
    if any(ord(c) < 32 and c not in '\n\t' or ord(c) == 127 for c in message):
        raise RuntimeError('The command contains terminal control characters.')
    if foreground_program(entry):
        return answer_program(entry, message, run)
    prompt = shell_prompt(entry, run)
    if not re.search(r'[$#>%❯➜]$', prompt):
        raise RuntimeError('Clear the existing terminal draft before sending a command.')
    buffer = 'tmux-mobile-shell-' + uuid.uuid4().hex
    buffer_pending = True
    try:
        run([paths.TMUX, 'load-buffer', '-b', buffer, '-'], input=message.encode(), check=True, capture_output=True, timeout=5)
        if shell_prompt(entry, run) != prompt:
            raise RuntimeError('The shell input changed. Try again after clearing its draft.')
        run([paths.TMUX, 'paste-buffer', '-p', '-d', '-b', buffer, '-t', entry['id']], check=True, capture_output=True, timeout=5)
        buffer_pending = False
        time.sleep(.1)
        shell_prompt(entry, run)  # Recheck the idle foreground shell before Enter.
        run([paths.TMUX, 'send-keys', '-t', entry['id'], 'Enter'], check=True, capture_output=True, timeout=5)
    finally:
        if buffer_pending:
            drop_buffer(buffer, run)
