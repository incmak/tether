"""The v2 gate: rules that Ruff and mypy lack, then every tool. Usage: python3 scripts/check_v2.py"""
import ast
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EDGE = {'codec.py', 'v1.py', 'mount.py', 'choice.py'}  # Raw data comes in here: JSON, v1 and HTTP headers.
LOCAL = sys.stdlib_module_names | {'v2'}
GONE = {'FileNotFoundError', 'ProcessLookupError', 'LEFT'}  # The error name already says everything.
TOOLS = (
    'python3 scripts/v2_types.py --check',
    'uvx ruff@0.17.8 check --config server/v2/pyproject.toml server/v2 scripts/check_v2.py',
    'uvx mypy@2.5.0 --config-file server/v2/pyproject.toml server/v2 scripts/check_v2.py',
    'ui/node_modules/.bin/tsc -p ui/src/v2',
    'ui/node_modules/.bin/eslint --max-warnings 0 ui/src/v2',
    'pnpm dlx knip@6.58.0 --directory ui --config knip.json',
    'pnpm dlx jscpd@5.4.4 --min-tokens 70 --threshold 1 --silent server/v2 ui/src/v2',
)


def can_be_none(node: ast.stmt) -> bool:
    return isinstance(node, ast.AnnAssign) and ast.unparse(node.annotation).endswith('| None')


def on_variant(node: ast.expr) -> bool:
    match node:
        case ast.Call(func=ast.Name(id='isinstance')) | ast.Compare(left=ast.Attribute(attr='kind')):
            return True
        case _:
            return False


def edge_faults(node: ast.AST) -> Iterator[str]:
    """Rules that do not apply where raw data comes in."""
    match node:
        case ast.Match(cases=[first, *_, ast.match_case(pattern=ast.MatchAs(pattern=None), guard=None, body=body)]):
            on_kind = isinstance(node.subject, ast.Attribute) and node.subject.attr == 'kind'
            if (on_kind or isinstance(first.pattern, ast.MatchClass)) and 'assert_never' not in ast.unparse(body[-1]):
                yield 'case _ hides a new variant: list the variants'
        case ast.Call(func=ast.Attribute(attr='get'), args=[ast.Constant(value=str()), *_]):
            yield '.get("key"): decode to a dataclass in an EDGE file'
        case ast.Import(names=[ast.alias(name=name), *_]) | ast.ImportFrom(module=str(name)):
            if name.partition('.')[0] not in LOCAL:
                yield f'import {name}: only v2/v1.py may import v1'
        case _:
            pass


def faults(node: ast.AST) -> Iterator[str]:
    match node:
        case ast.ClassDef(body=body) if sum(map(can_be_none, body)) > 2:
            yield 'three fields that can be None: use a union on kind'
        case ast.If(test=test, orelse=[ast.If(test=other)]) if on_variant(test) and on_variant(other):
            yield 'a chain on the variant hides a missing one: use match'
        case ast.ExceptHandler(body=[ast.Pass() | ast.Continue() | ast.Return(value=None | ast.Constant())]):
            if node.type is None or ast.unparse(node.type) not in GONE:
                yield 'swallowed error: report it, or return a state that names it'
        case _:
            pass


def check(paths: list[Path], callers: list[Path]) -> Iterator[str]:
    words = Counter(re.findall(r'\w+', ' '.join(path.read_text() for path in paths + callers)))
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text())):
            found = [*faults(node), *([] if path.name in EDGE else edge_faults(node))]
            if isinstance(node, ast.FunctionDef | ast.ClassDef) and words[node.name] == 1:
                found.append(f'{node.name} is never used: delete it')
            yield from (f'{path.relative_to(ROOT)}:{getattr(node, "lineno", 1)}: {why}' for why in found)


def main() -> int:
    v1 = [path for path in (ROOT / 'server').glob('*.py') if not path.name.startswith('test_')]
    found = list(check(sorted((ROOT / 'server/v2').rglob('*.py')), v1))
    print('\n'.join(found))
    running = [subprocess.Popen(tool.split(), cwd=ROOT) for tool in TOOLS]
    failed = [tool for tool, code in zip(TOOLS, [run.wait() for run in running], strict=True) if code]
    print('\n'.join(f'FAILED: {tool}' for tool in failed) or 'v2 tools passed')
    return 1 if found or failed else 0


if __name__ == '__main__':
    sys.exit(main())
