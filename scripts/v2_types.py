"""Writes ui/src/v2/types.ts from server/v2/types.py, so the page and the server cannot disagree.

Usage: python3 scripts/v2_types.py [--check]
"""
import dataclasses
import hashlib
import importlib
import sys
import types
import typing
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE, TARGET = ROOT / 'server/v2/types.py', ROOT / 'ui/src/v2/types.ts'
PLAIN: Mapping[object, str] = {str: 'string', int: 'number', float: 'number', bool: 'boolean', type(None): 'null'}
JSON = 'export type Json = string | number | boolean | null | readonly Json[] | { readonly [key: string]: Json }'


class Writer:
    def __init__(self) -> None:
        sys.path.insert(0, str(ROOT / 'server'))
        self.module = importlib.import_module('v2.types')
        self.generic: object = vars(self.module)['T']
        self.fact: object = vars(self.module)['Fact']
        self.unions = {repr(value): name for name, value in vars(self.module).items()
                       if name not in ('Fact', 'Json', 'T', 'TypeVar', 'Generic', 'Literal', 'TypeAlias') and self.union(value)}

    @staticmethod
    def union(value: object) -> bool:
        return typing.get_origin(value) in (typing.Union, types.UnionType, typing.Literal)

    def name(self, hint: object) -> str:
        """The TypeScript type of one Python annotation. Raises TypeError for one it does not know."""
        origin, args = typing.get_origin(hint), typing.get_args(hint)
        if hint == self.generic:
            return 'T'
        if isinstance(hint, type) and hint in PLAIN:
            return PLAIN[hint]
        if dataclasses.is_dataclass(hint) and isinstance(hint, type):
            return hint.__name__
        if repr(hint) in self.unions:
            return self.unions[repr(hint)]
        if origin is typing.Literal:
            return ' | '.join(f"'{arg}'" for arg in args)
        if origin is tuple:
            return f'readonly {self.name(args[0])}[]' if ' ' not in self.name(args[0]) else f'readonly ({self.name(args[0])})[]'
        if origin is Mapping:
            return '{ readonly [key: string]: Json }'
        return self.either(args)

    def either(self, args: tuple[object, ...]) -> str:
        """Fact[X] arrives here as Known[X] | Unknown | Unsupported."""
        first = args[0] if args else None
        if len(args) == 3 and typing.get_origin(first) is self.module.Known:
            return f'Fact<{self.name(typing.get_args(first)[0])}>'
        if not args:
            raise TypeError('v2_types.py cannot write a type of server/v2/types.py. Use a plain one.')
        return ' | '.join(self.name(arg) for arg in args)

    def record(self, found: type) -> str:
        hints = typing.get_type_hints(found, vars(self.module))
        names = [item.name for item in dataclasses.fields(found)]
        fields = '; '.join(f'{name}: {self.name(hints[name])}' for name in sorted(names, key=lambda name: name != 'kind'))
        return f'export type {found.__name__}{"<T>" if found is self.module.Known else ""} = {{ {fields} }}'

    def lines(self) -> list[str]:
        shape = hashlib.sha256(SOURCE.read_bytes()).hexdigest()[:12]
        lines = ['// Written by scripts/v2_types.py from server/v2/types.py. Do not edit.', f"export const SHAPE = '{shape}'", JSON]
        for name, value in vars(self.module).items():
            if isinstance(value, type) and value.__module__ == 'v2.types':
                lines.append(self.record(value))
            elif name == 'Fact':
                lines.append('export type Fact<T> = Known<T> | Unknown | Unsupported')
            elif repr(value) in self.unions:
                literal = typing.get_origin(value) is typing.Literal
                lines.append(f'export type {name} = ' + ' | '.join(
                    f"'{arg}'" if literal else self.name(arg) for arg in typing.get_args(value)))
        return lines


def main() -> int:
    text = '\n'.join(Writer().lines()) + '\n'
    if '--check' in sys.argv:
        same = TARGET.is_file() and TARGET.read_text() == text
        print('types.ts matches types.py' if same else 'types.ts is old: run python3 scripts/v2_types.py')
        return 0 if same else 1
    TARGET.write_text(text)
    return 0


if __name__ == '__main__':
    sys.exit(main())
