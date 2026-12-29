"""Changing part of a stored record without losing a change made at the same moment.

Several servers share one store, so reading a record, changing it and writing it back can
undo what another request saved in between. `change_key` and `change_field` write only if the
record still says what was read, or is still missing if it was, and otherwise read again.
tests/watch.py fails a test in which a record is read and then written over without this.
"""

from collections.abc import Callable
from typing import Any

from . import page_reads

TRIES = 8

# Given the record as it is now (None: there is none), what it should say. None: leave it.
Edit = Callable[[str | None], str | None]


class KeepsChangingError(RuntimeError):
    """The record was changed by someone else at every try. Nothing was written."""


def change_key(store: Any, key: str, edit: Edit) -> str | None:
    """Change the string `key`, keeping its expiry; one that `edit` makes new has none.
    Answers what was written, or None when `edit` left it alone."""
    # `replace` first: on a signing store it checks and signs, `swap` would not.
    swap = getattr(store, "replace", None) or getattr(store, "swap", None)
    for _ in range(TRIES):
        with page_reads.read_anew():
            old = store.get(key)
        new = edit(old)
        if new is None:
            return None
        if swap is None:
            store.set(key, new)
            return new
        if new == old or swap(key, old, new):
            return new
    raise KeepsChangingError("a stored record kept changing; nothing was written")


def change_field(store: Any, key: str, field: str, edit: Edit) -> str | None:
    """`change_key` for one field of a hash."""
    swap = getattr(store, "hreplace", None) or getattr(store, "hswap", None)
    for _ in range(TRIES):
        with page_reads.read_anew():
            old = store.hget(key, field)
        new = edit(old)
        if new is None:
            return None
        if swap is None:
            store.hset(key, field, new)
            return new
        if new == old or swap(key, field, old, new):
            return new
    raise KeepsChangingError("a stored record kept changing; nothing was written")
