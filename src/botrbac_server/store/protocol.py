"""What every storage backend answers to: the `KeyValueStore` protocol, the tuples its
batch calls take, and the helpers that fall back to single steps on a store without them."""

import re
from datetime import UTC, datetime
from typing import Any, Protocol

# Inbox rows are msg_id|link_id|created_epoch|expires_epoch|unread. Anything else is dropped.
_INBOX_TOKEN = re.compile(r"^([^|]+)\|([^|]+)\|([0-9]+)\|([0-9]+)\|([01])\Z")

# (key, hash field) for `read_many`; the field is None for a plain string.
Read = tuple[str, str | None]
# (key, lifetime in seconds) for `log_row`'s once key.
Once = tuple[str, int]
# (counter key, lifetime in seconds, limit) for one of `log_row`'s budgets.
Budget = tuple[str, int, int]
# (list key, row) for the note `log_row` leaves when a budget first runs out.
OverNote = tuple[str, str]
# (once key, what to keep under it, list keys, row) for `log_rows`. With no list keys it
# only sets the once key.
NewRow = tuple[str, str, tuple[str, ...], str]
# (hash key, field, value) to set in the same step as `log_rows`.
HashValue = tuple[str, str, str]


def parse_inbox_token(value: str) -> tuple[str, str, int, int, bool] | None:
    """Return msg_id, link_id, created epoch, expires epoch, and unread. None if malformed."""
    match = _INBOX_TOKEN.fullmatch(value)
    if match is None:
        return None
    return (
        match.group(1),
        match.group(2),
        int(match.group(3)),
        int(match.group(4)),
        match.group(5) == "1",
    )


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class KeyValueStore(Protocol):
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str, ex: int | None = None) -> None: ...
    def delete(self, key: str) -> None: ...
    def hset(self, key: str, field: str, value: str) -> None: ...
    def hget(self, key: str, field: str) -> str | None: ...
    def hgetall(self, key: str) -> dict[str, str]: ...
    def hdel(self, key: str, field: str) -> None: ...
    def lpush(self, key: str, value: str) -> None: ...
    def ltrim(self, key: str, start: int, stop: int) -> None: ...
    def lrange(self, key: str, start: int, stop: int) -> list[str]: ...
    def lrem(self, key: str, value: str) -> int: ...
    def lreplace(self, key: str, old: str, new: str) -> int: ...
    def ldrop_expired(self, key: str, now: int) -> int: ...
    def incr(self, key: str, ex: int, by: int = 1) -> int:
        """Add `by` to a counter in one step and return the new value, never below zero.
        A counter that was not there starts at zero, with lifetime `ex`; later calls keep
        that lifetime. A negative `by` gives back what was taken."""
        ...

    def set_if_absent(self, key: str, value: str, ex: int) -> bool: ...
    def getdel(self, key: str) -> str | None:
        """Read a string and delete it in one step, so only one caller gets it."""
        ...

    def swap(self, key: str, old: str | None, new: str) -> bool:
        """Replace a string with `new` only if it still says `old`. Keeps its expiry.
        `old` None: only if there is none, and the new one does not expire."""
        ...

    def replace_list(self, key: str, items: list[str]) -> None:
        """Make list `key` exactly `items` (newest first, as `lrange` returns) in one step."""
        ...

    def read_many(self, reads: list[Read]) -> list[str | None]:
        """`get` (field None) or `hget` for each entry, in order, in one round trip."""
        ...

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
        """Put `value` at the head of list `key` and keep the list at `max_items`, in one
        round trip, subject to two checks that run in the same step:

        - `once`: only when that key is not there yet (it is then set, with its lifetime).
          A repeat changes nothing and answers "repeat".
        - `budgets`: each counter goes up by one (starting its lifetime at 1). The row is
          kept, "kept", only while every counter is within its limit. Otherwise it is
          dropped, "over"; the one time a single counter first passes its limit, `over`
          (a row for another list) is written instead and the answer is "noted".
        """
        ...

    def log_rows(self, rows: list[NewRow], ex: int, also: HashValue | None = None) -> list[bool]:
        """Many rows in one round trip, all or none. Each goes to the head of its lists,
        in the order given, only when its once key is not there yet (it is then set, with
        lifetime `ex`). `also` is set in the same step. Answers which rows were new. The
        once keys in one call must differ, and the caller trims the lists."""
        ...


def read_many(store: Any, reads: list[Read]) -> list[str | None]:
    """`store.read_many`, or one read at a time on a store that has no batch."""
    batch = getattr(store, "read_many", None)
    if batch is not None:
        return list(batch(reads))
    return [store.get(key) if field is None else store.hget(key, field) for key, field in reads]


def log_row_in_steps(
    store: Any,
    key: str,
    value: str,
    max_items: int,
    *,
    once: Once | None = None,
    budgets: tuple[Budget, ...] = (),
    over: OverNote | None = None,
) -> str:
    """`log_row` out of the single operations: what the one-step versions must match."""

    def push(target: str, row: str) -> None:
        store.lpush(target, row)
        store.ltrim(target, 0, max_items - 1)

    if once is not None and not store.set_if_absent(once[0], "1", ex=once[1]):
        return "repeat"
    counts = [(store.incr(counter, ex=ex), limit) for counter, ex, limit in budgets]
    passed = [n for n, limit in counts if n > limit]
    if not passed:
        push(key, value)
        return "kept"
    if over is not None and len(passed) == 1 and any(n == limit + 1 for n, limit in counts):
        push(*over)
        return "noted"
    return "over"


def log_row(store: Any, key: str, value: str, max_items: int, **checks: Any) -> str:
    """`store.log_row`, or the same in single steps on a store that has no such call."""
    one_step = getattr(store, "log_row", None)
    if one_step is not None:
        return str(one_step(key, value, max_items, **checks))
    return log_row_in_steps(store, key, value, max_items, **checks)


def log_rows_in_steps(
    store: Any, rows: list[NewRow], ex: int, also: HashValue | None = None
) -> list[bool]:
    """`log_rows` out of the single operations. Here a failure can leave the rows before
    it stored; the one it stopped at is not remembered as stored."""
    new = []
    for once, mark, lists, row in rows:
        new.append(bool(store.set_if_absent(once, mark, ex=ex)))
        if not new[-1]:
            continue
        try:
            for key in lists:
                store.lpush(key, row)
        except Exception:
            store.delete(once)
            raise
    if also is not None:
        store.hset(*also)
    return new


def log_rows(store: Any, rows: list[NewRow], ex: int, also: HashValue | None = None) -> list[bool]:
    """`store.log_rows`, or the same in single steps on a store that has no such call."""
    one_step = getattr(store, "log_rows", None)
    if one_step is not None:
        return list(one_step(rows, ex, also))
    return log_rows_in_steps(store, rows, ex, also)
