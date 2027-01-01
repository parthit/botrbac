"""Reading JSON that has to be an object.

`json.loads` answers whatever the text holds: a list, a number, null. Code that then calls
`.get` on it fails with an error nobody catches, and a page or a call answers 500. Use
`json_object` where only an object makes sense; it raises ValueError for the rest, as for
text that is not JSON. scripts/mypy_json.py makes mypy refuse an unchecked `json.loads`.

A record of a dataclass is read with `record_of`, which checks that each field is the type
the class says, and one that stays a dict with `shaped`. Elsewhere `texts` says whether the
fields a record cannot do without are there.
"""

import json
import types
import typing
from typing import Any


def json_object(raw: str | bytes) -> dict[str, Any]:
    """The object in `raw`. ValueError when it is not JSON, or is JSON of another kind."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"not a JSON object: {type(data).__name__}")
    return data


def texts(data: dict[str, Any], *names: str) -> bool:
    """Whether each of `names` is in `data` as text that says something."""
    return all(isinstance(data.get(name), str) and data[name] for name in names)


def record_of[T](cls: type[T], data: dict[str, Any]) -> T:
    """The dataclass `cls` from a stored object. Names it does not have are left out, so a
    record saved by a newer version still reads. ValueError when a field is missing that has
    no default, or is not the type the class says: `id` null is no id."""
    hints = typing.get_type_hints(cls)
    known = {name: value for name, value in data.items() if name in hints}
    for name, value in known.items():
        if not _fits(value, hints[name]):
            raise ValueError(f"{cls.__name__}.{name} is a {type(value).__name__}")
    try:
        return cls(**known)
    except TypeError as exc:
        raise ValueError(f"{cls.__name__}: a field is missing") from exc


def shaped(data: dict[str, Any], hints: dict[str, Any]) -> dict[str, Any]:
    """`data`, once each field of `hints` is in it with the type named there. ValueError
    otherwise. Fields that `hints` does not name are left as they are."""
    for name, hint in hints.items():
        if name not in data or not _fits(data[name], hint):
            raise ValueError(f"{name} is missing or not what it has to be")
    return data


def _fits(value: Any, hint: Any) -> bool:
    if isinstance(hint, types.UnionType) or typing.get_origin(hint) is typing.Union:
        return any(_fits(value, one) for one in typing.get_args(hint))
    kind = typing.get_origin(hint) or hint
    if kind is Any or not isinstance(kind, type):
        return True
    if isinstance(value, bool):
        return kind is bool
    return isinstance(value, (int, float) if kind is float else kind)
