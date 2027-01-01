"""The in-memory backend: `MemoryStore`, for tests and for local development without a
database. What the other backends do in one round trip it does under one lock."""

import threading
import time
from collections.abc import Callable
from typing import Any

from .protocol import (
    Budget,
    HashValue,
    NewRow,
    Once,
    OverNote,
    Read,
    log_row_in_steps,
    log_rows_in_steps,
    parse_inbox_token,
)


class MemoryStore:
    """Thread-safe in-memory store with expiring keys. Per process only."""

    kind = "memory"

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._values: dict[str, tuple[float | None, Any]] = {}

    def _live(self, key: str) -> Any:
        item = self._values.get(key)
        if item is None:
            return None
        expires, value = item
        if expires is not None and expires <= self._clock():
            del self._values[key]
            return None
        return value

    def get(self, key: str) -> str | None:
        with self._lock:
            value = self._live(key)
            return value if isinstance(value, str) else None

    def getdel(self, key: str) -> str | None:
        """Return a string value and delete it. Expired keys disappear."""
        with self._lock:
            value = self._live(key)
            self._values.pop(key, None)
            return value if isinstance(value, str) else None

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        with self._lock:
            expires = self._clock() + ex if ex else None
            self._values[key] = (expires, value)

    def swap(self, key: str, old: str | None, new: str) -> bool:
        """Replace a string with `new` only if it still says `old` (None: is not there).
        Keeps its expiry."""
        with self._lock:
            if self._live(key) != old:
                return False
            self._values[key] = (None if old is None else self._values[key][0], new)
            return True

    def hswap(self, key: str, field: str, old: str | None, new: str) -> bool:
        """Replace one hash field with `new` only if it still says `old` (None: is not there)."""
        with self._lock:
            current = self._live(key)
            if current is None and old is None:
                current = {}
                self._values[key] = (None, current)
            if not isinstance(current, dict) or current.get(field) != old:
                return False
            current[field] = new
            return True

    def delete(self, key: str) -> None:
        with self._lock:
            self._values.pop(key, None)

    def hset(self, key: str, field: str, value: str) -> None:
        with self._lock:
            current = self._live(key)
            if not isinstance(current, dict):
                current = {}
                self._values[key] = (None, current)
            current[field] = value

    def hget(self, key: str, field: str) -> str | None:
        with self._lock:
            current = self._live(key)
            return current.get(field) if isinstance(current, dict) else None

    def hgetall(self, key: str) -> dict[str, str]:
        with self._lock:
            current = self._live(key)
            return dict(current) if isinstance(current, dict) else {}

    def hdel(self, key: str, field: str) -> None:
        with self._lock:
            current = self._live(key)
            if isinstance(current, dict):
                current.pop(field, None)

    def lpush(self, key: str, value: str) -> None:
        with self._lock:
            current = self._live(key)
            if not isinstance(current, list):
                current = []
                self._values[key] = (None, current)
            current.insert(0, value)

    def ltrim(self, key: str, start: int, stop: int) -> None:
        with self._lock:
            current = self._live(key)
            if isinstance(current, list):
                end = None if stop == -1 else stop + 1
                current[:] = current[start:end]

    def lrange(self, key: str, start: int, stop: int) -> list[str]:
        with self._lock:
            current = self._live(key)
            if not isinstance(current, list):
                return []
            end = None if stop == -1 else stop + 1
            return list(current[start:end])

    def lrem(self, key: str, value: str) -> int:
        with self._lock:
            current = self._live(key)
            if not isinstance(current, list):
                return 0
            kept = [item for item in current if item != value]
            removed = len(current) - len(kept)
            current[:] = kept
            return removed

    def lreplace(self, key: str, old: str, new: str) -> int:
        with self._lock:
            current = self._live(key)
            if not isinstance(current, list):
                return 0
            replaced = 0
            for index, item in enumerate(current):
                if item == old:
                    current[index] = new
                    replaced += 1
            return replaced

    def ldrop_expired(self, key: str, now: int) -> int:
        """Remove expired or malformed inbox rows. A concurrent push of a new row stays."""
        with self._lock:
            current = self._live(key)
            if not isinstance(current, list):
                return 0
            kept = []
            removed = 0
            for item in current:
                parsed = parse_inbox_token(item)
                if parsed is not None and parsed[3] > now:
                    kept.append(item)
                else:
                    removed += 1
            current[:] = kept
            return removed

    def incr(self, key: str, ex: int, by: int = 1) -> int:
        """Add `by` and return the new value. An expired key starts again from zero."""
        with self._lock:
            current = self._live(key)
            if isinstance(current, str) and current.isdigit():
                # A fixed window, like Redis: the first hit sets the expiry, later ones keep it.
                expires = self._values[key][0]
                count = max(int(current) + by, 0)
            else:
                expires = self._clock() + ex if ex else None
                count = max(by, 0)
            self._values[key] = (expires, str(count))
            return count

    def set_if_absent(self, key: str, value: str, ex: int) -> bool:
        """Set `key` only when it is missing or expired. True when this caller won."""
        with self._lock:
            if self._live(key) is not None:
                return False
            expires = self._clock() + ex if ex else None
            self._values[key] = (expires, value)
            return True

    def replace_list(self, key: str, items: list[str]) -> None:
        """Replace a list in one step. `items` is newest-first, the same order as `lrange`."""
        with self._lock:
            self._values[key] = (None, list(items))

    def scan_keys(self, prefix: str, kind: str | None = None) -> list[str]:
        kinds = {"string": str, "hash": dict, "list": list}
        with self._lock:
            return [
                key
                for key in list(self._values)
                if key.startswith(prefix)
                and (value := self._live(key)) is not None
                # An emptied hash or list is no key in Redis or Postgres either.
                and (isinstance(value, str) or len(value) > 0)
                and (kind is None or isinstance(value, kinds[kind]))
            ]

    # These go through this store's own single operations, so a subclass that watches or
    # fails one of them (the tests have several) sees these calls too.
    def read_many(self, reads: list[Read]) -> list[str | None]:
        return [self.get(key) if field is None else self.hget(key, field) for key, field in reads]

    def log_row(
        self,
        key: str,
        value: str,
        max_items: int,
        *,
        once: Once | None = None,
        budgets: tuple[Budget, ...] = (),
        over: OverNote | None = None,
    ) -> str:
        return log_row_in_steps(self, key, value, max_items, once=once, budgets=budgets, over=over)

    def log_rows(self, rows: list[NewRow], ex: int, also: HashValue | None = None) -> list[bool]:
        return log_rows_in_steps(self, rows, ex, also)
