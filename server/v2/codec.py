"""Raw JSON in, typed fields out. The only v2 file with json.loads."""
import json
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from datetime import datetime

from v2.types import Json


class Obj:
    """One JSON object. A missing or wrong field reads as '', None, an empty Obj or (). `has` tells them apart."""
    __slots__ = ('raw',)

    def __init__(self, raw: object) -> None:
        self.raw: Mapping[str, object] = raw if isinstance(raw, dict) else {}

    def has(self, key: str) -> bool:
        return self.raw.get(key) is not None

    def text(self, key: str) -> str:
        value = self.raw.get(key)
        return value if isinstance(value, str) else ''

    def number(self, key: str) -> float | None:
        value = self.raw.get(key)
        return value if isinstance(value, int | float) and not isinstance(value, bool) else None

    def flag(self, key: str) -> bool:
        return self.raw.get(key) is True

    def off(self, key: str) -> bool:
        """An explicit false. A missing field is not off."""
        return self.raw.get(key) is False

    def obj(self, key: str) -> 'Obj':
        return Obj(self.raw.get(key))

    def items(self, key: str) -> 'tuple[Obj, ...]':
        value = self.raw.get(key)
        return tuple(Obj(item) for item in value) if isinstance(value, list) else ()

    def texts(self, key: str) -> tuple[str, ...]:
        value = self.raw.get(key)
        return tuple(item for item in value if isinstance(item, str)) if isinstance(value, list) else ()

    def keys(self) -> tuple[str, ...]:
        return tuple(self.raw)


def parse(data: str | bytes) -> Obj:
    """Raises ValueError for text that is not JSON."""
    return Obj(json.loads(data))


def stamp(text: str) -> float:
    """ISO time -> epoch seconds. Raises ValueError when it is not a time."""
    return datetime.fromisoformat(text).timestamp()


def to_json(value: object) -> Json:
    """A types.py value (or a tuple of them) as plain JSON."""
    if is_dataclass(value) and not isinstance(value, type):
        plain: Json = json.loads(json.dumps(asdict(value)))
        return plain
    if isinstance(value, tuple):
        return [to_json(item) for item in value]
    raise TypeError(type(value).__name__)
