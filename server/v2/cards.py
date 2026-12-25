"""v1's status card as a Turn: Pick, Form or Look. Package P1."""
import re
from collections.abc import Callable
from typing import Literal

from v2.codec import Obj
from v2.facts import Ask
from v2.types import Action, Form, Idle, Json, Look, Option, Pick, Post, Prompt, Question, Turn, Unknown, Waiting, Working
from v2.v1 import V1, Entry

REVISION = re.compile(r'[0-9a-f]{64}')


def waiting(v1: V1, tab: Entry, card: Obj, ask: Ask) -> Turn:
    """The open question of the card, else what its state says. `since` comes from the caller: the card has no time."""
    if prompt := _prompt(v1, tab, card):
        return Waiting(ask.since, prompt)
    match card.text('state'):
        case 'Working':
            return Working(ask.since)
        case 'Idle' | 'Stopped':
            return Idle(ask.since, 'none')
        case _:
            return Unknown(ask.why, ask.since)


def _prompt(v1: V1, tab: Entry, card: Obj) -> Prompt | None:
    """The first match wins."""
    attention, approval = card.obj('attention'), card.obj('approval')
    if attention.off('requiresResponse'):       # an open panel that asks nothing
        attention = Obj(None)
    if attention.has('askBridge'):
        return _bridge(tab, attention.obj('askBridge'))
    target = v1.target(tab)
    if card.has('holdEpoch'):       # from before the screen was read
        target['holdEpoch'] = card.text('holdEpoch')
    if approval.raw:
        return _approval(target, approval)
    if attention.raw:
        return _menu(target, attention)
    if card.has('plan'):
        return Look('plan', 'Plan to review', card.text('plan'), 'markdown')
    if card.text('state') in ('Approval', 'Input needed'):
        return Look('', card.text('state'), '')
    return None


def _brief(text: str) -> str:
    return ' · '.join([line.strip() for line in text.splitlines() if line.strip()][:2])[:200]


def _bridge(tab: Entry, asked: Obj) -> Prompt:
    """A question that Claude's hook holds open. Its answers carry no hold epoch."""
    id = asked.text('id')

    def post(choice: str) -> Post:
        return Post('/mobile/api/ask-answer', {
            'session': tab.id, 'thread': tab.thread or None, 'id': id, 'nonce': asked.text('nonce'),
            'requestId': f'v2-{id}-{choice}'[:128], 'choice': choice})
    actions = tuple(Action(row.text('label'), _tone(row.text('tone')), post(row.text('id'))) for row in asked.items('choices'))
    if asked.text('kind') == 'ask':
        questions = tuple(
            Question(row.text('header'), row.text('question'), row.flag('multiSelect'),
                     tuple(Option(option.text('label'), option.text('description')) for option in row.items('options')))
            for row in asked.items('questions'))
        return Form(id, questions[0].text if len(questions) == 1 else f'{len(questions)} questions', questions,
                    post('answer'), tuple(action for action in actions if action.act != post('answer')))
    if asked.text('kind') == 'plan':
        return Pick(id, 'Plan to review', asked.text('plan'), actions, 'markdown')
    detail = asked.obj('detail')
    command = detail.text('command')
    parts = [command or detail.text('path'), detail.text('preview'), *(row.text('text') for row in detail.items('flags')),
             'Only part of this request is visible.' if detail.flag('truncated') else '']
    return Pick(id, f'Run "{_brief(command)}"?' if command else f'Allow {detail.text("title")}?',
                '\n'.join(part for part in parts if part) or detail.text('description'), actions)


def _tone(tone: str) -> Literal['main', 'plain', 'danger']:
    match tone:
        case 'primary':
            return 'main'
        case 'danger':
            return 'danger'
        case _:
            return 'plain'


def _pick(id: str, title: str, text: str, options: tuple[Obj, ...], post: Callable[[int, str], Post]) -> Prompt:
    """One button for each option that needs no typing. An option without a number cannot be answered here."""
    taps = [(row.text('text'), row.number('id')) for row in options if not row.flag('free')]
    actions = tuple(Action(label, 'plain' if i else 'main', post(int(choice), label))
                    for i, (label, choice) in enumerate(taps) if choice is not None)
    return Pick(id, title, text, actions) if actions and len(actions) == len(taps) else Look(id, title, text)


def _approval(target: dict[str, Json], card: Obj) -> Prompt:
    id, text, options = card.text('id'), card.text('text'), card.items('options')
    title = _brief(text) or 'Approval needed'
    if not id or not card.flag('actionable') or card.has('acp') or card.flag('showWhole'):     # v1 answers these two on its own page
        return Look(id, title, text)
    warnings = [f'{row.text("text")}: {row.text("detail")}' for row in options if row.has('detail')]
    return _pick(id, title, '\n'.join([text, *warnings]), options, lambda choice, label: Post(
        '/mobile/api/approval', {**target, 'approval': id, 'choice': choice}))


def _menu(target: dict[str, Json], card: Obj) -> Prompt:
    id, text, revision = card.text('id'), card.text('text'), card.text('menu_verified')
    title = card.text('question') or _brief(text) or 'Input needed'
    ticks = any(row.has('checked') for row in card.items('options'))         # one tap cannot answer a list of ticks
    if card.text('reason') != 'menu' or not REVISION.fullmatch(revision) or ticks or card.has('trust'):
        return Look(id, title, text)
    return _pick(id, title, text, card.items('options'), lambda choice, label: Post(
        '/mobile/api/menu', {**target, 'choice': choice, 'label': label, 'revision': revision}))
