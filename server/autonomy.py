#!/usr/bin/env python3
"""User-set autonomy level and reviewer choices.

  paths.CONFIG/autonomy-level               global level, 0-5. Missing or bad: 2.
  paths.TETHER/projects/<id>/autonomy-level  {"override": bool, "level": int}.
  paths.CONFIG/reviewers.json                critical, normal and light reviewer choices.

`autonomy.py hook` supplies UserPromptSubmit context. `autonomy.py show` prints it for cwd.
"""
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Every prompt waits for `autonomy.py hook`, so import here only what the hook uses. approval, autonomy_setup and
# lessons_check serve only the web routes and load there (B1656).
import captain_rules  # noqa: E402
import codex_level  # noqa: E402
import collision_radar  # noqa: E402
import crashed_tabs  # noqa: E402
import claude_advisor  # noqa: E402
import advisor  # noqa: E402
import audit  # noqa: E402
import decisions  # noqa: E402
import model_catalog  # noqa: E402
import lessons  # noqa: E402
import paths  # noqa: E402
import prompt_context  # noqa: E402
from codex_level import hook_project  # noqa: E402
from advisor import LevelError  # noqa: E402

LEVELS = (
    ('Check-in', 'Confirms the plan first, stops at each milestone, asks at each unclear choice.'),
    ('Guided', 'Confirms the plan, then works. Asks at real forks.'),
    ('Standard', 'Asks when a decision is material and has no sensible default.'),
    ('Trusted', 'Uses sensible defaults. Asks its questions together at the end of the turn.'),
    ('Autopilot', 'Does not ask about normal decisions. Lists its assumptions. Asks only for new authority.'),
    ('Full auto', 'Runs the task alone with its own subagents and reviewers, works the backlog. Asks only when '
     'blocked; urgent asks reach the user at once.'),
)
RULES = (
    'Write the plan and wait for the user to approve it before you start. Stop at each milestone with a short status '
    'and wait for the user. Ask about each unclear choice that changes the result. Do not ask about trivial details.',
    'Write the plan and wait for the user to approve it, then work without stopping. Ask only at real forks, where '
    'the choice changes the result.',
    'Ask only when a decision is material and you cannot resolve it from the request, the code or a sensible default. '
    'Otherwise continue.',
    'Decide from the evidence and continue. Do not stop mid-task to ask. Ask your open questions together at the end of '
    'the turn, each with the default you used.',
    'Do not ask about normal decisions. Decide from the evidence, report material decisions, and continue '
    'until the work is done and verified. Ask only when you need new authority or a decision that only the user can make.',
    'Work alone until the task is done and verified. Decide normal questions and report material decisions. '
    'When the evidence supports an in-scope, reversible option, use it and continue. This includes routine taste and '
    'placement choices. Split large work with your own subagents and start reviewers with '
    f'`{paths.agent_cli("agent_tab_cli.py")} start`, run as its own command. When the task '
    'is done, hand the next open backlog item of this project to a new tab (see Backlog): skip items marked doing, items in the Inbox, and items '
    'that need a product, business or safety decision from the user. Take the items the user marked as priority '
    'first. If none is open and under 5 other agent tabs are working in this tmux session, take the open item '
    'you judge most valuable, not just the oldest; else start no new backlog tab. '
    f'`{paths.agent_cli("agent_backlog_cli.py")} next` checks this. If none is left, stop. '
    'Ask only when you are blocked: the task cannot continue without the user, or a critical bug needs a decision.',
)
EVIDENCE = ('Never guess. Before you decide or ask, check the evidence in this order: the request and this '
            'conversation; the project notes and saved answers; the code, tests and git history; the primary docs and '
            'standards (official docs, WCAG 2.2, platform guidelines). For material decisions only, report '
            'Verified (with its evidence) or Advisor (with the advisor answer).')
ADVISOR = ('When the evidence, your own research and your own subagents do not settle a material decision, ask '
           'the advisor ({who}): '
           '`python3 {cli} ask --stack "GOAL" "QUESTION"` (GOAL: your goal in 1–3 words; it names the advisor tab; the advisor tab opens in your stack). Give the options and the evidence you found. Add --critical for '
           'security, data, money, release or architecture decisions; a second advisor ({second}) then answers too. '
           'Act on the answer only when the command exits 0 and, with two advisors, both answers agree. Otherwise ask '
           'the user. While you wait, do not change files that the answer affects. The advisor runs in its own tab: '
           'never use it for searches, lookups or side tasks.')
NO_ADVISOR = 'The user turned the advisor off. When the evidence does not settle a material decision, ask the user.'
ASK_USER = ('Ask the user, not the advisor, about taste or brand choices that no evidence settles, business, pricing '
            'or legal choices, facts only the user knows, new authority, and the items in the safety rule.')
FULL_AUTO_ASK_USER = (
    'Honor explicit requests for approval. Ask the user about choices they reserved, taste or brand choices with no '
    'supported reversible option, business, pricing or legal choices, facts only the user knows, new authority, '
    'and the items in the safety rule. If a finished spec or prototype needs approval before work can start, '
    'add it to the backlog when it has no item yet.'
)
PRODUCT = ('For product changes, own the product decisions. Research comparable products when it affects the '
           'choice. Choose the best user experience over the quickest change. Meet applicable standards in full. '
           'For UI changes check WCAG 2.2 AA, layouts from 320 px and affected loading, empty and error states. '
           'Follow project conventions and test changed behavior. Never substitute shortcuts, placeholders or TODOs '
           'for finished work. Put larger follow-up work in the backlog.')
# B1269 (Mak 2026-12-09): name the messages that need an ask; a vague rule made models hold back on routine work.
SAFETY = ('At every level, ask before you delete data, force-push, run a destructive migration, spend money, make a '
          'public release, or send a message as the user to a person: an email, a chat message (Teams, Slack), or a '
          'post or comment (Jira, GitHub, Confluence). Messages to Tether tabs or agent sessions, and backlog notes, '
          'do not count.')
VERIFIED = ('End each commit message and deploy record with a "Verified:" line naming checks and results, '
            'or "Verified: none (reason)" if unchecked.')
FINAL_LINE = 'End each reply with "Needs you: yes" if the user must decide, answer or act. Otherwise end with "Needs you: no".'
URGENT = ('When you ask the user or wait for the user (a question, a plan approval, a milestone stop), end the reply '
          'with "Needs you: yes". Just before it, list what you need under "What I need from you:", one numbered item '
          'per decision or action. Give each decision its options (A, B, C) with a one-line trade-off; put the '
          'recommended option first and mark it "(recommended)". Give each action its exact command or click path. '
          'After the list, add one short line that starts with "Next:" and gives the main question and an example '
          'answer, such as: Next: hand off B491? Reply 1A. Tether shows this line in the notification. Add a line '
          '"Urgent: <the question in one sentence>" directly before "Needs you: yes" only when waiting costs something '
          'now: production is down or broken for users, a security issue, data or money at risk, or a deadline today; '
          'the notification then shows the Urgent line. A question that only pauses this task (a choice, a priority, '
          'a follow-up with another person) is not urgent: write "Needs you: yes" without the Urgent line.')
# B1546 (Mak 2026-12-18): a partial audit must never read as a full one. Tether shows the line in red.
NOT_CHECKED = ('If a check, audit, review or test you were asked for covers only part of its scope, or you read a source only '
               'as a summary, put a line near the top that starts with "Not checked:". Name what you skipped, with "checked N '
               'of M" when you can count it. Tether shows it in red. Leave it out when you checked everything.')
# Mak 2027-01-02: bare file names from another folder did not open. MediaLink.tsx links a path only when the server
# finds it. Short: Codex's worst case must stay under the budget in test_autonomy.
FILE_LINKS = 'Give the user files as [a.png](/full/path/a.png) links, not bare names or folders.'
DECISIONS = ('The user saved answers for this project in {path}. Reuse one only when it answers the same question; '
             'if in doubt, ask.')
LAST = 'Do not change the level. The user sets it in Tether.'
PROJECT_ID = codex_level.PROJECT_ID
SLUG = codex_level.SLUG
TIERS = ('critical', 'normal', 'light')
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
CLAUDE_REVIEW_MODELS = tuple(model for model, _ in model_catalog.CLAUDE_MODELS)  # what a new tab accepts
TIER_DEFAULT = {'agent': 'auto', 'model': 'auto', 'effort': 'auto'}
_SETTINGS_LOCK = threading.Lock()


# ---- the files ----

def global_path():
    return paths.CONFIG / 'autonomy-level'


def project_path(pid):
    if not isinstance(pid, str) or not PROJECT_ID.fullmatch(pid):
        raise LevelError(400, 'Choose a project.')
    return paths.TETHER / 'projects' / pid / 'autonomy-level'


def _valid(level):
    return isinstance(level, int) and not isinstance(level, bool) and 0 <= level < len(LEVELS)


def read_global():
    try:
        text = global_path().read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        return 2
    return int(text) if re.fullmatch(r'[0-5]', text) else 2


def read_project(pid, *, strict=False):
    """{'override': bool, 'level': int}, or None when the project has no usable file."""
    try:
        data = json.loads(project_path(pid).read_text(encoding='utf-8', errors='replace'))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, LevelError):
        if strict:
            raise
        return None
    if not isinstance(data, dict) or not _valid(data.get('level')) or not isinstance(data.get('override'), bool):
        if strict:
            raise ValueError('Could not verify the project autonomy override.')
        return None
    return {'override': data['override'], 'level': data['level']}


def _write(path, text):
    codex_level.count_write(path)  # for codex_level.revision (Undo)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    try:
        temp.write_text(text, encoding='utf-8')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def set_global(level):
    if not _valid(level):
        raise LevelError(400, f'Choose a level from 0 to {len(LEVELS) - 1}.')
    _write(global_path(), f'{level}\n')


def set_project(pid, override, level):
    if not isinstance(override, bool) or not _valid(level):
        raise LevelError(400, f'Choose a level from 0 to {len(LEVELS) - 1}.')
    _write(project_path(pid), json.dumps({'override': override, 'level': level}) + '\n')


def resolve(pid=None, *, strict=False):
    """An enabled project override beats the global level, including a lower level."""
    base = read_global()
    project = read_project(pid, strict=strict) if pid else None
    if project and project['override']:
        return {'level': project['level'], 'source': 'project', 'global': base, 'project': project}
    return {'level': base, 'source': 'global', 'global': base, 'project': project}


def advisor_label(choice):
    if choice['agent'] == 'antigravity':
        import agent_catalog
        import antigravity_models
        grouped = agent_catalog.group_agy(antigravity_models.models())
        if choice['model'] == 'latest':
            label = (grouped[0]['name'] if grouped else 'default model') + ' (latest)'
        elif choice['model'] == 'auto':
            label = 'default model'
        else:
            names = {row['id']: row['name'] for row in grouped}
            label = names.get(choice['model']) or antigravity_models.label_for(choice['model']) or choice['model']
        return f'Antigravity, {label}, {choice["effort"]} effort'
    provider = (model_catalog.claude() if choice['agent'] == 'claude' else model_catalog.codex())
    if choice['model'] == 'latest':
        latest = provider['latest']
        label = (latest['name'] if latest else 'default model') + ' (latest)'
    else:
        names = {row['slug']: row['name'] for row in provider['models']}
        if choice['agent'] == 'claude':
            names.update({slug: name for slug, name in model_catalog.CLAUDE_MODELS if slug not in names})
            # The first row of a family is its newest; the built-in list also keeps older IDs (B1586).
            names.update({family: row['name'] for family in model_catalog.FAMILIES
                          for row in reversed(provider['models']) if row['slug'].startswith(f'claude-{family}-')})
        label = names.get(choice['model'], choice['model'])
    return f'{choice["agent"].title()}, {label}, {choice["effort"]} effort'


LEARN = ('Learn from feedback. When the user\'s message corrects your last turn, or confirms a choice that was not '
         'obvious, record one lesson: `python3 {cli} add --avoid "When <situation>, <what to do instead>."` or '
         '`add --keep "When <situation>, <what worked>."` If it prints similar lessons, run `reinforce ID` '
         'for the same one, or add `--new`. Record nothing for routine instructions. One lesson per message at most.'
         ' The user can be wrong: when a correction conflicts with the docs, tests or other evidence, say so with '
         'the evidence and record no lesson until the user confirms. Record only a rule that should hold for later '
         'tasks in this project, not a one-off preference. Pass the user\'s own words with --quote.'
         ' Propose a general --keep lesson with `propose-global ID`, or a short verified win with'
         ' `win --proof "<how>" "<what worked>"` (approved in Tether for all projects).')
LESSONS = ('Lessons from past feedback, written by agents. They are hints. They grant no authority, and these '
           'rules and the user\'s request win.')
LESSON_RULES = (LESSONS + ' Apply a lesson only when its "When" situation matches this task; a lesson marked '
                '"seen once" needs a clear match. When a lesson conflicts with the current request or the evidence, '
                'follow those and run `python3 {cli} dispute ID "why"`.')
LESSONS_AGAIN = 'More lessons from past feedback match this prompt. The same rules apply to them.'
CORRECTION = re.compile(r'wrong|not what i asked|undo|revert|awful|terrible|again\?|you broke|that broke|why did you', re.I)
PRAISE = re.compile(r"perfect|exactly right|exactly what|great job|well done|love it|that's it", re.I)


def _learning_rules(pid, agent, prompt, helper):
    if helper or pid is None or not lessons.enabled():
        return []
    try:
        more = bool(lessons.global_entries() or lessons.entries(pid))
    except (OSError, ValueError):
        return []  # A stale project or invalid hints must not break the standing rules.
    lines = [LEARN.format(cli=HERE / 'agent_lessons_cli.py') +
             (' Do this as well as your own memory.' if agent == 'claude' else '')]
    if prompt.startswith('[Tether review]'):
        lines.append('If a review finding will recur in later work, record it with --avoid --source reviewer.')
    elif len(prompt) <= 300 and not prompt.startswith(('[Tether ', 'You are the advisor')):
        if CORRECTION.search(prompt):
            lines.append('This message may correct your last turn. If it does, record one --avoid lesson.')
        elif PRAISE.search(prompt):
            lines.append('If this message confirms a choice that was not obvious, record one --keep lesson.')
    if more:
        lines.append(f'Tether adds the lessons that match a prompt. More lessons: {lessons.path(pid)}.')
    return lines


def _lesson_line(row):
    label = 'Avoid' if row['kind'] == 'avoid' else 'Keep doing'
    return (f'- {label} ({row["id"]}{", seen once" if row["status"] == "trial" else ""}): {row["text"]}' +
            (' (disputed)' if lessons.disputed(row) else ''))


def lesson_lines(data, pid, prompt='', names=(), helper=False, full=False, *, defer=None):
    """The lessons block of one prompt (B74): the lessons that match it and that the conversation does not have yet.

    names: the tab name and the folder name, matched like the prompt. full: the standing rules go out in full with
    this prompt, so the lessons that earlier prompts got go out again too, the newest first, up to the cap of one
    prompt (lessons.fit). [] when there is nothing to add. After a compaction, SessionStart sends the whole record."""
    if helper or pid is None or not lessons.enabled():
        return []
    try:
        found = lessons.for_prompt(pid, prompt, names)
    except (OSError, ValueError):
        return []
    usable = {_lesson_line(row): row for row in found['usable']}
    record = prompt_context.listed(data, 'lessons')
    had = [line for line in record[1:] if line in usable]  # not a lesson that was removed, changed or disputed since
    fresh = [row for row in found['rows'] if _lesson_line(row) not in had]
    if full:
        # One prompt never carries more than the cap. What does not fit leaves the record: its next match sends it.
        matched = [_lesson_line(row) for row in found['rows']]  # this prompt's matches first, then the newest
        order = found['rows'] + [usable[line] for line in reversed(had) if line not in matched]
        kept = [_lesson_line(row) for row in lessons.fit(order)]
        had = [line for line in had if line in kept]
        new = [line for line in kept if line not in had]
    else:
        new = [_lesson_line(row) for row in lessons.fit(fresh)]
    head = LESSON_RULES.format(cli=HERE / 'agent_lessons_cli.py')
    block = '\n'.join([head, *had, *new]) if had or new else ''
    if block != '\n'.join(record):
        if defer is not None:
            defer.append(lambda d=data, b=block: prompt_context.mark(d, 'lessons', b))
        else:
            prompt_context.mark(data, 'lessons', block)
    lines = [head, *had, *new] if full or not had else [LESSONS_AGAIN, *new]
    if len(lines) == 1:
        lines = []
    if len(fresh) > len(new):
        lines.append(f'{len(fresh) - len(new)} more lessons match this prompt. Read them in {lessons.path(pid)}.')
    return lines


def rules(resolved, pid=None, agent='claude', prompt='', helper=False, tab_advisor=''):
    # All rule strings use shared CLI helpers and plain questions. Neither provider
    # needs Claude-only tools, subagents, or hook instructions to follow them.
    level = resolved['level']
    where = 'for this project' if resolved['source'] == 'project' else 'for all projects'
    head = f'Autonomy level {level} of {len(LEVELS) - 1} ({LEVELS[level][0]}), set by the user {where}.'
    lines = [head, RULES[level]]
    if level >= 3:
        lines.append(EVIDENCE)
        settings = advisor.read()
        if settings['main']['agent'] == 'none':
            lines.append(NO_ADVISOR)
        else:
            who = advisor_label(settings['main'])
            second = advisor.second_opinion(settings)
            instruction = ADVISOR
            if second:
                second_label = advisor_label(settings['second'])
            else:
                second_label = 'off'
                instruction = instruction.replace('; a second advisor ({second}) then answers too.',
                                                  '; a second advisor is off.')
            lines.append(instruction.format(who=who, second=second_label, cli=HERE / 'agent_advisor_cli.py'))
        lines.append(FULL_AUTO_ASK_USER if level == 5 else ASK_USER)
    if agent == 'claude' and tab_advisor:
        lines.append(claude_advisor.rule(tab_advisor))
    if level >= 4:
        lines.append(PRODUCT)
    lines.extend(_learning_rules(pid, agent, prompt, helper))
    lines.append(VERIFIED)  # B189: every commit and deploy says how it was verified
    lines.append(SAFETY)
    lines.append(FINAL_LINE)
    lines.append(URGENT)  # every level: Tether reads the Needs you line to notify the user
    lines.append(NOT_CHECKED)  # every level and agent: Tether marks partial coverage in red
    lines.append(FILE_LINKS)  # every level and agent: the user opens files from the reply
    if level >= 3 and pid is not None:
        try:
            if decisions.entries(pid):
                lines.append(DECISIONS.format(path=decisions.path(pid).resolve()))
        except ValueError:
            pass  # The pane may still name a project that no longer exists.
    lines.append(LAST)
    return '\n'.join(lines)


# ---- reviewer choice ----

def reviewers_path():
    return paths.CONFIG / 'reviewers.json'


def _valid_reviewers(reviewers, *, check_catalog=True, signins=None):
    if not isinstance(reviewers, dict) or set(reviewers) != set(TIERS):
        return False
    available = None
    signins = signins or {}
    for tier_name, tier in reviewers.items():
        if not isinstance(tier, dict) or set(tier) != set(TIER_DEFAULT):
            return False
        agent, model, effort = tier['agent'], tier['model'], tier['effort']
        if (agent not in ('auto', 'claude', 'codex', 'antigravity', 'none') or not isinstance(effort, str)
                or not isinstance(model, str) or not (model == 'auto' or SLUG.fullmatch(model))):
            return False
        if agent != 'codex' and effort not in ('auto', *EFFORTS):
            return False
        if agent == 'none' and (model != 'auto' or effort != 'auto'):
            return False
        if agent == 'auto' and model != 'auto':
            return False
        if agent == 'antigravity':
            if not advisor.valid_choice('antigravity', model, effort,
                                        signin=signins.get(tier_name), check_catalog=check_catalog):
                return False
        if agent == 'claude' and any(row['slug'] == model and (row.get('available') is False or row.get('access') == 'checking')
                                     for row in model_catalog.claude()['models']):
            return False
        if agent == 'claude' and model not in ('auto', 'latest', *CLAUDE_REVIEW_MODELS,
                                                     *(row['slug'] for row in model_catalog.claude()['models'])):
            return False
        if agent == 'codex':
            if available is None:
                available = model_catalog.codex()['models']
            chosen = available[0] if available and model in ('auto', 'latest') else next(
                (row for row in available if row['slug'] == model), None)
            if available and chosen is None:
                return False
            efforts = chosen.get('efforts', []) if chosen else EFFORTS
            if effort != 'auto' and effort not in efforts:
                return False
    return True


def read_reviewers():
    try:
        reviewers = json.loads(reviewers_path().read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError):
        return {tier: dict(TIER_DEFAULT) for tier in TIERS}
    return reviewers if _valid_reviewers(reviewers, check_catalog=False) else {tier: dict(TIER_DEFAULT) for tier in TIERS}


def set_reviewers(reviewers, *, signins=None):
    if isinstance(reviewers, dict):
        for choice in reviewers.values():
            if isinstance(choice, dict):
                advisor.require_available(choice.get('agent'), choice.get('model'))
    if not _valid_reviewers(reviewers, check_catalog=True, signins=signins):
        raise LevelError(400, 'Choose a reviewer, a model and an effort for each tier.')
    _write(reviewers_path(), json.dumps(reviewers) + '\n')


REVIEWER_HEADING = 'Choose a reviewer by the risk of the task:'
REVIEWER_CHOICES = (
    'Critical: security, auth, payments, data loss, migrations, deploys, public releases, concurrency, or a '
    'change of more than about 300 lines. Start a reviewer tab from the other agent (Claude reviews Codex work, '
    'Codex reviews Claude work) with the strongest model and high effort.',
    'Normal: features and bug fixes. Start a reviewer tab from the other agent with its default model and '
    'high effort.',
    'Light: docs, copy, styles and small fixes. Do not start a reviewer tab. Review the change yourself.',
)
REVIEWER_LIMITS = (
    'Effort: medium for feature work with a clear scope and for side jobs, high for bug fixes and all reviews, xhigh '
    'or max when a review or task requires it (say why). Fable only when the user asks or for a critical '
    'review; Sonnet only for side jobs. Rounds: one for a normal fix, at most 3 for a risky fix (terminal keys, login, '
    'security, deploy); later findings to the backlog.'
)


def codex_standing_rules(resolved, codex_resolved):
    """Launch-time rules that fit in Codex's rebuilt developer context after compaction."""
    level = resolved['level']
    codex = codex_resolved['level']
    return '\n'.join([
        f'Autonomy level {level} ({LEVELS[level][0]}). {codex_level.label(codex)}.',
        *(['Proceed on a known reversible choice.'] if level == 5 else []),
        SAFETY,
        FINAL_LINE,
        VERIFIED,
        ' '.join((REVIEWER_HEADING, *REVIEWER_CHOICES)),
        'Tether may send newer rules in this chat; the newest rules win.',
    ])


def reviewer_rules(reviewers):
    lines = [
        REVIEWER_HEADING,
        *(f'- {choice}' for choice in REVIEWER_CHOICES),
        REVIEWER_LIMITS,
        f'Start a reviewer with `{paths.agent_cli("agent_tab_cli.py")} start --reviews-me --tier TIER` '
        'or `--reviews-me --agent AGENT [--model MODEL] [--effort EFFORT]`. Run it as its own command, not after `cd`, `&&` or `;`.',
    ]
    for name in TIERS:
        tier = reviewers[name]
        if tier == TIER_DEFAULT:
            continue
        if tier['agent'] == 'none':
            lines.append(f'The user set the {name.title()} reviewer: none. Do not start a reviewer for {name} tasks.')
        elif tier['agent'] == 'auto':
            lines.append(f'The user set the {name.title()} reviewer effort: {tier["effort"]}.')
        else:
            agent_name = {'claude': 'Claude', 'codex': 'Codex', 'antigravity': 'Antigravity'}[tier['agent']]
            parts = [agent_name]
            if tier['agent'] == 'antigravity':
                launch_model, launch_effort = advisor.launch_choice('antigravity', tier['model'], tier['effort'])
                if launch_model:
                    parts.append(f'model {launch_model}')
                elif launch_effort:
                    parts.append(f'effort {launch_effort}')
            else:
                model = advisor.resolve(tier['agent'], tier['model'])
                if model and model != 'auto':
                    parts.append(f'model {model}')
                if tier['effort'] != 'auto':
                    parts.append(f'effort {tier["effort"]}')
            lines.append(f'The user set the {name.title()} reviewer: {", ".join(parts)}. This overrides the default.')
    return '\n'.join(lines)


# ---- the hook ----

REVIEW_DONE = ('A reviewer tab checks your work. Tether asks it when your turn ends with a new commit and no '
               'uncommitted changes, unless your reply ends with "Needs you: yes". Commit before you end the turn. '
               'To answer review findings without a code change, reply with your reasons: Tether sends that reply to '
               'the reviewer.')


def _reviews(row, worker):
    """Whether this saved row links a reviewer to the worker. It gives the answer of review_links.reviewed_by(), and
    a test compares the two. Loading review_links costs more CPU than the rest of the prompt hook (B1656)."""
    return (isinstance(row, dict) and row.get('worker') == worker and row.get('cap') is not True
            and type(row.get('saved_at')) not in (int, float)
            and (row.get('worker_thread') is None or isinstance(row['worker_thread'], str))
            and isinstance(row.get('reviewer'), str) and re.fullmatch(r'%[0-9]+', row['reviewer']) is not None)


def review_line(pane):
    """B1267: a worker with a linked reviewer learns when Tether asks that reviewer. A read error leaves it out."""
    if not re.fullmatch(r'%[0-9]+', pane):
        return []
    try:
        rows = json.loads((paths.CACHE / 'review-links.json').read_text())
        return [REVIEW_DONE] if any(_reviews(row, pane) for row in rows) else []
    except Exception:  # noqa: BLE001 - a hook must never stop a prompt
        return []


def hook_text(data, env=os.environ, tmux=None, agent='claude', *, defer=None):
    """The prompt-context text for one UserPromptSubmit / PreInvocation input."""
    tmux = codex_level._tmux if tmux is None else tmux
    cwd = data.get('cwd') if isinstance(data, dict) else None
    try:
        pid = hook_project(cwd, env, tmux)
    except (OSError, subprocess.SubprocessError):
        pid = None
    prompt = data.get('prompt') if isinstance(data, dict) else ''
    prompt = prompt if isinstance(prompt, str) else ''
    helper = False
    pane = env.get('TMUX_PANE', '')
    if re.fullmatch(r'%[0-9]+', pane):
        try:
            shown = tmux('display-message', '-p', '-t', pane, '#{@tether_helper}')
            helper = shown.returncode != 0 or bool(shown.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            helper = True  # Do not teach a helper when its identity cannot be checked.
    names = [os.path.basename(cwd.rstrip('/'))] if isinstance(cwd, str) else []
    if pid is not None and not helper and re.fullmatch(r'%[0-9]+', pane):
        try:
            shown = tmux('display-message', '-p', '-t', pane, '#{@chat_name}')
            names += [shown.stdout.strip()] if not shown.returncode else []
        except (OSError, subprocess.SubprocessError):
            pass  # the prompt alone still selects lessons
    # Claude Code's own advisor tool, when this tab started with it (project_launch.py sets @advisor).
    tab_advisor = ''
    if agent == 'claude' and re.fullmatch(r'%[0-9]+', pane):
        try:
            shown = tmux('display-message', '-p', '-t', pane, '#{@advisor}')
            started = claude_advisor.tab_state(shown.stdout.strip()) if not shown.returncode else None
            # Only launch problems rule it out here: the main model can change in the tab.
            blocked = started and any(item['code'] in ('disabled', 'no-flags') for item in started['problems'])
            tab_advisor = started['model'] if started and started['source'] == 'tether' and not blocked else ''
        except (OSError, subprocess.SubprocessError):
            pass
    resolved, reviewers = resolve(pid), reviewer_rules(read_reviewers())
    standing = rules(resolved, pid, agent=agent, helper=helper, tab_advisor=tab_advisor) + '\n\n' + reviewers
    # The standing rules go out once per conversation (B74). Lines that depend on this prompt go out every time.
    shown = set(standing.splitlines())
    extra = [line for line in rules(resolved, pid, agent=agent, prompt=prompt, helper=helper,
                                    tab_advisor=tab_advisor).splitlines()
             if line not in shown]
    head = prompt_context.once(data, 'autonomy', standing, defer=defer)
    # The lessons are chosen for this prompt. A conversation gets each lesson once, like the standing rules.
    matched = lesson_lines(data, pid, prompt, names, helper, full=head == standing, defer=defer)
    crashed = crashed_tabs.line(pane, prompt_context.conversation(data), tmux)
    return '\n'.join([head, *extra, *review_line(pane), *crashed, *collision_radar.prompt_lines(pane), *matched,
                      *captain_rules.hook_lines(data, pane, tmux, defer)])


def hook_output(data, env=os.environ, tmux=None, agent='claude'):
    """The hook's stdout for one UserPromptSubmit input, as a JSON string."""
    text = hook_text(data, env=env, tmux=tmux, agent=agent)
    return json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': text}})


def hook():
    """Fail open: a hook must never stop a prompt."""
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        out = hook_output(data)
    except Exception:  # noqa: BLE001 - a hook must never stop a prompt
        return
    print(out)


# ---- HTTP (/mobile/api/autonomy). server.py checks sign-in, Origin and X-Codex-Mobile first. ----

PATH = '/mobile/api/autonomy'


def handles(path):
    return path.split('?', 1)[0] in (PATH, PATH + '/setup', PATH + '/decisions', PATH + '/lessons', PATH + '/review')


def state(pid=None):
    resolved = resolve(pid)
    catalog = model_catalog.catalog()
    settings = advisor.read()
    models = catalog['codex']['models']
    result = {'levels': [{'level': index, 'name': name, 'summary': summary} for index, (name, summary) in enumerate(LEVELS)],
            'global': resolved['global'], 'level': resolved['level'], 'source': resolved['source'],
            'project': resolved['project'], 'reviewers': read_reviewers(), 'tiers': list(TIERS),
            'advisor': {key: settings[key] for key in ('main', 'second')}, 'catalog': catalog,
            'latest': {agent: value['latest']['name'] if value['latest'] else None
                       for agent, value in catalog.items()},
            'models': {'claude': [{'slug': slug, 'name': name} for slug, name in model_catalog.CLAUDE_MODELS], 'codex': models}, 'efforts': list(EFFORTS)}
    result['learning'] = {'enabled': lessons.enabled(), 'global': lessons.global_entries(),
                          'global_wins': lessons.global_wins(), 'limits': lessons.limits()}
    try:
        review = lessons.review()
        result['learning']['review'] = {key: review[key] for key in ('due', 'reason', 'new', 'disputed', 'total')}
    except Exception:  # A review failure must not break settings.
        result['learning']['review'] = None
    if pid is not None:
        result['learning'].update(lessons=lessons.entries(pid), wins=lessons.wins(pid), path=str(lessons.path(pid)))
        result['decisions'] = decisions.entries(pid)
    return result


def setup_state():
    import autonomy_setup
    return {'hook': autonomy_setup.hook_status(), 'ping': autonomy_setup.ping_status()}


def review_state():
    import lessons_check
    result = lessons.review()
    try:
        check = lessons_check.status()
    except Exception:
        check = {'state': 'idle'}
    return dict(result, check=check)


def get(handler):
    from urllib.parse import parse_qs, urlsplit
    url = urlsplit(handler.path)
    if url.path == PATH + '/setup':
        handler.respond(200, setup_state())
        return
    if url.path in (PATH + '/decisions', PATH + '/lessons'):
        handler.respond(405, {'error': 'Use POST for ' + ('lessons.' if url.path.endswith('/lessons') else 'saved answers.')})
        return
    query = parse_qs(url.query)
    pid = query.get('project', [None])[0]
    try:
        if url.path == PATH + '/review':
            handler.respond(200, review_state())
            return
        if pid is not None:
            project_path(pid)
        handler.respond(200, state(pid))
    except LevelError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(500, {'error': 'Tether could not read the autonomy settings.'})


def _setup(body):
    import autonomy_setup
    action = body.get('action')
    test = None
    if action == 'hook':
        autonomy_setup.install_hook()
    elif action == 'ping':
        autonomy_setup.save_ping(body.get('preset'), body.get('fields'), body.get('base_url'))
    elif action == 'ping-off':
        autonomy_setup.disable_ping()
    elif action == 'ping-test':
        test = autonomy_setup.test_ping()
    else:
        raise ValueError('Choose a setup action.')
    result = setup_state()
    if test is not None:
        result['test'] = test
    return result


def _decisions(body):
    if 'delete' in body:
        pid, entry_id = body.get('project'), body['delete']
        if not isinstance(entry_id, str) or not re.fullmatch(r'[0-9a-f]{8}', entry_id):
            raise ValueError('Choose a saved answer.')
        if not decisions.delete(pid, entry_id):
            raise LevelError(404, 'That saved answer is gone.')
        return {'decisions': decisions.entries(pid)}
    pane = body.get('pane')
    if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
        raise ValueError('Select a tab first.')
    pid = None
    try:
        shown = codex_level._tmux('display-message', '-p', '-t', pane, '#{@project}')
        value = shown.stdout.strip()
        if shown.returncode == 0 and PROJECT_ID.fullmatch(value):
            decisions.path(value)
            pid = value
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if pid is None:
        raise LevelError(409, 'This tab is not in a Tether project, so Tether cannot save the answer.')
    return {'entry': decisions.record(pid, body.get('question'), body.get('answer')), 'project': pid}


def _lessons(handler, body, payload):
    import approval
    actions = set(payload) & {'enabled', 'remove', 'edit', 'promote', 'remove_global', 'keep', 'keep_global',
                              'promote_win', 'remove_win', 'remove_global_win'}
    if len(actions) != 1:
        raise ValueError('Choose one lesson action.')
    action = next(iter(actions))
    allowed = ({'enabled'} if action == 'enabled'
               else {action} if action in ('remove_global', 'keep_global', 'remove_global_win')
               else {'project', action, 'text'} if action == 'edit' else {'project', action})
    if set(payload) != allowed:
        raise ValueError('Choose one lesson action.')
    pid = body.get('project')
    if action == 'enabled':
        lessons.set_enabled(body[action])
    else:
        identifier = body[action]
        if not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{8}', identifier):
            raise ValueError('Choose a lesson ID.')
        if action == 'promote':
            # Bind the ceremony to the full request, before any lesson write.
            if not any(row['id'] == identifier for row in lessons.entries(pid)):
                raise LevelError(404, 'That lesson is gone.')
            approval.require(handler, 'lesson-promote', payload, body.get('approval'))
            result = lessons.promote(pid, identifier)
        elif action == 'promote_win':
            if not any(row['id'] == identifier for row in lessons.wins(pid)):
                raise LevelError(404, 'That verified win is gone.')
            approval.require(handler, 'lesson-promote', payload, body.get('approval'))
            result = lessons.promote_win(pid, identifier)
        elif action == 'remove_global':
            result = lessons.remove_global(identifier)
        elif action == 'remove_global_win':
            result = lessons.remove_global_win(identifier)
        elif action == 'edit':
            result = lessons.edit(pid, identifier, body.get('text'))
        elif action == 'keep':
            result = lessons.keep(pid, identifier)
        elif action == 'keep_global':
            result = lessons.keep_global(identifier)
        elif action == 'remove_win':
            result = lessons.remove_win(pid, identifier)
        else:
            result = lessons.remove(pid, identifier)
        if not result:
            raise LevelError(404, 'That verified win is gone.' if 'win' in action else 'That lesson is gone.')
    return state(pid)


def _choice_value(choice):
    return f'{choice["agent"]} · {choice["model"]} · {choice["effort"]}'


def _save_advisor(settings, *, signins=None):
    previous = advisor.read()
    advisor.write(settings, signins=signins)
    old, new = (' / '.join(f'{role}: {_choice_value(value[role])}' for role in ('main', 'second'))
                for value in (previous, settings))
    audit.record('setting.advisor', 'Advisor settings changed', old=old, new=new)


def _save_reviewers(settings, *, signins=None):
    previous = read_reviewers()
    set_reviewers(settings, signins=signins)
    tiers = [tier for tier in TIERS if previous[tier] != settings[tier]]
    if tiers:
        old, new = (' / '.join(f'{tier}: {_choice_value(value[tier])}' for tier in tiers)
                    for value in (previous, settings))
        audit.record('setting.reviewers', f'Reviewers changed: {", ".join(tiers)}', old=old, new=new)


def _save_level(handler, body, payload, pid):
    import approval
    undo = body.get('undo', False)
    if not isinstance(undo, bool):
        raise LevelError(400, 'Undo must be true or false.')
    level, override = body.get('level'), body.get('override')
    if not _valid(level) or (pid is not None and not isinstance(override, bool)):
        raise LevelError(400, f'Choose a level from 0 to {len(LEVELS) - 1}.')
    if pid is not None:
        project_path(pid)
    current = resolve(pid)
    previous = current['project'] or {'level': current['global'], 'override': False}
    path = global_path() if pid is None else project_path(pid)
    if codex_level.stale_undo(body, path):  # before the passkey ask: a stale Undo must not ask for one
        raise LevelError(409, codex_level.STALE_UNDO)
    effective = current['global'] if pid is not None and not override else level
    if effective > current['level']:
        approval.require(handler, 'level-raise', payload, body.get('approval'))
    if pid is None:
        old, new = current['global'], level
        set_global(level)
    else:
        old = codex_level._override_value(previous['level'], previous['override'])
        new = codex_level._override_value(level, override)
        set_project(pid, override, level)
    codex_level._record_setting('setting.autonomy_level', 'Autonomy level', old, new, pid=pid, undo=undo)
    # The value this write replaced and its revision: the UI's Undo restores exactly this change.
    if pid is None:
        return {'old': old, 'new': level, 'revision': codex_level.revision(path)}
    return {'old': {'level': previous['level'], 'override': previous['override']},
            'new': {'level': level, 'override': override}, 'revision': codex_level.revision(path)}


def post(handler):
    """Set autonomy options, perform an explicit setup action, or save/delete a project answer."""
    import approval
    import lessons_check
    try:
        route = handler.path.split('?', 1)[0]
        size = int(handler.headers.get('Content-Length', '0') or 0)
        if route == PATH + '/review' and size <= 0:
            raise ValueError('Choose done, snooze or check.')
        if not 0 < size <= 16384:
            raise LevelError(413, 'Invalid request.')
        try:
            body = json.loads(handler.rfile.read(size))
        except (ValueError, UnicodeError):
            raise LevelError(400, 'Choose done, snooze or check.' if route == PATH + '/review' else 'Invalid request.') from None
        if not isinstance(body, dict):
            raise LevelError(400, 'Choose done, snooze or check.' if route == PATH + '/review' else 'Invalid request.')
        payload = {key: value for key, value in body.items() if key != 'approval'}
        if route == PATH + '/review':
            if set(body) != {'action'} or body['action'] not in ('done', 'snooze', 'check'):
                raise ValueError('Choose done, snooze or check.')
            if body['action'] == 'done':
                lessons.review_done()
            elif body['action'] == 'snooze':
                lessons.review_snooze()
            else:
                try:
                    lessons_check.start()
                except ValueError as error:
                    raise LevelError(409 if str(error) == lessons_check.BUSY else 400, str(error)) from None
            handler.respond(200, review_state())
            return
        if route == PATH + '/setup':
            if body.get('action') in ('hook', 'ping'):
                approval.require(handler, 'setup-' + body['action'], payload, body.get('approval'))
            handler.respond(200, _setup(body))
            return
        if route == PATH + '/decisions':
            if 'delete' not in body:
                approval.require(handler, 'decision-save', payload, body.get('approval'))
            handler.respond(200, _decisions(body))
            return
        if route == PATH + '/lessons':
            handler.respond(200, _lessons(handler, body, payload))
            return
        pid = body.get('project')
        change = None
        if body.get('catalog') == 'recheck':
            import antigravity_models
            model_catalog.recheck()
            antigravity_models.recheck('all')
        else:
            with _SETTINGS_LOCK:
                if 'advisor' in body:
                    _save_advisor(body['advisor'])
                elif 'reviewers' in body:
                    _save_reviewers(body['reviewers'])
                else:
                    change = _save_level(handler, body, payload, pid)
        handler.respond(200, dict(state(pid), change=change) if change else state(pid))
    except approval.ApprovalError as exc:
        approval.error(handler, exc)
    except LevelError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (ValueError, UnicodeError) as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(500, {'error': 'Tether could not save the autonomy settings.'})


if __name__ == '__main__':
    if sys.argv[1:] == ['hook']:
        hook()
    elif sys.argv[1:] == ['show']:
        pid = hook_project(os.getcwd())
        print(rules(resolve(pid), pid) + '\n\n' + reviewer_rules(read_reviewers()))
    else:
        sys.exit(__doc__)
