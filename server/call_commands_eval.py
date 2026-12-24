"""Check command fixtures offline or score the speech worker with --live."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import call_commands

DEFAULT_CASES = Path(__file__).with_name('fixtures') / 'call_commands' / 'cases.json'
# Every real card shows a question. Cases without their own use this one.
DEFAULT_ASK = 'PR 12 passes its checks. Can I merge it with plan A?'


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError('Expected an ISO timestamp with an offset.')
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise ValueError('Expected an ISO timestamp with an offset.')
    return when.timestamp()


def load_cases(path):
    fixture = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(fixture, dict) or not isinstance(fixture.get('zone'), str):
        raise ValueError('Expected a fixture with a time zone.')
    now, zone = _timestamp(fixture.get('now')), ZoneInfo(fixture['zone'])
    cases = fixture.get('cases')
    if not isinstance(cases, list) or len(cases) < 60:
        raise ValueError('Expected at least 60 command cases.')
    phrases, actions = set(), set()
    for index, case in enumerate(cases, 1):
        if (not isinstance(case, dict) or not isinstance(case.get('text'), str) or not case['text'].strip()
                or (case['text'], case.get('question')) in phrases or case.get('action') not in call_commands.ACTIONS):
            raise ValueError(f'Invalid or duplicate case {index}.')
        action = case['action']
        keys = {'text', 'action', 'question'}
        if not isinstance(case.get('question', ''), str):
            raise ValueError(f'Invalid question in case {index}.')
        if action == 'snooze':
            minutes = case.get('minutes', 120)
            if type(minutes) is not int or not 1 <= minutes <= 1440:
                raise ValueError(f'Invalid minutes in case {index}.')
            keys.add('minutes')
        if action in ('dnd', 'stop_today'):
            _timestamp(case.get('until'))
            keys.add('until')
        if case.keys() - keys:
            raise ValueError(f'Unexpected fields in case {index}.')
        phrases.add((case['text'], case.get('question')))
        actions.add(action)
    if actions != set(call_commands.ACTIONS):
        raise ValueError('Cases must cover every action.')
    return now, zone, cases


def score(cases, now, zone, *, live):
    passed, total = Counter(), Counter()
    for index, case in enumerate(cases, 1):
        action = case['action']
        total[action] += 1
        expected_until = None
        if action == 'snooze':
            expected_until = now + case.get('minutes', 120) * 60
        elif action in ('dnd', 'stop_today'):
            expected_until = _timestamp(case['until'])
        worker = call_commands.classify if live else lambda *_: {k: v for k, v in case.items() if k not in ('text', 'question')}
        try:
            command = call_commands.interpret(case['text'], now=now, zone=zone, classify=worker,
                                              question=case.get('question', DEFAULT_ASK))
        except call_commands.BrainDown:
            print(f'Case {index}: command worker unavailable.', file=sys.stderr)
            continue
        if command.action == action and command.until == expected_until:
            passed[action] += 1
        else:
            print(f'Case {index}: expected {action} with the fixture time, got {command.action}.', file=sys.stderr)
    return passed, total


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', type=Path, default=DEFAULT_CASES)
    parser.add_argument('--live', action='store_true')
    args = parser.parse_args(argv)
    try:
        now, zone, cases = load_cases(args.cases)
    except (OSError, ValueError, ZoneInfoNotFoundError):
        print('Invalid command fixture.', file=sys.stderr)
        return 1
    passed, total = score(cases, now, zone, live=args.live)
    print('Worker and rules' if args.live else 'Offline rules')
    for action in sorted(total):
        print(f'{action:<12} {passed[action]}/{total[action]}')
    print(f'{"Overall":<12} {passed.total()}/{total.total()}')
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(main())
