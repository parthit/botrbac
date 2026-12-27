"""One dashboard page reads each store key once.

A dashboard page asks the store for the same things from several places: the allowlist
for the list and again for a count, the connected apps for the page and again for their
names, a person's pairings for a badge and again for the summary. Each is a network
round trip (an HTTPS request to Upstash, a statement to Postgres). While a page is being
built (`page_reads()` in dashboard.py, GET pages of a signed-in person only), a read
that was already made for this page is answered from what the store said then.

Rules this module keeps:

- Only inside `page_reads()`. `/mcp`, the OAuth endpoints, form posts and everything
  else read the store every time: no assistant's access check ever goes
  through here.
- It lives exactly as long as that page. It is held in a context variable and closed
  when the page is done; a worker thread that outlives the page reads straight through.
- Only plain reads (`get`, `hget`, `hgetall`, `lrange`, `read_many`) are remembered, by
  their full key, so one person's value can never answer for another's key. What is
  remembered is what the store returned, before signatures are checked: every check
  above the store (signatures, expiry, tenancy) still runs on each read.
- Any other store call made while the page is built (a write, a counter, a clean-up)
  drops what was remembered for the key it names, so the page reads its own changes. A
  read that was on its way when that happened is returned to its caller but not kept.
- Only the store that holds the full key remembers (`PrefixedStore` with the app's own
  prefix), so a change is matched to what was read by the exact key in the database,
  whichever person's view of the store it was made through.
- Two threads asking for the same key at once make one round trip: the second waits for
  the first. That is what lets a page start its reads side by side (`warm`) and then use
  them where it always did.

The trade-off, accepted on purpose: a page shows the store as it was at one moment
within the few hundred milliseconds it took to build, even if someone else changed a
record meanwhile.
"""

import copy
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

# The store calls that only read. Everything else is treated as a change.
READS = frozenset({"get", "hget", "hgetall", "lrange", "read_many"})


class _Pending:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.kept = False


class _PageReads:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.values: dict[tuple[Any, ...], Any] = {}
        self.pending: dict[tuple[Any, ...], _Pending] = {}
        # Goes up with every change, so a read that started before one is not kept.
        self.generation = 0
        self.closed = False


_current: ContextVar[_PageReads | None] = ContextVar("page_reads", default=None)


@contextmanager
def page_reads() -> Iterator[None]:
    """Remember store reads until the block ends (one dashboard page)."""
    reads = _PageReads()
    token = _current.set(reads)
    try:
        yield
    finally:
        _current.reset(token)
        with reads.lock:
            reads.closed = True
            reads.values.clear()


@contextmanager
def read_anew() -> Iterator[None]:
    """Read the store itself until the block ends, also while a page is being built. For
    work that must see what another request just did: renewing a connection, ending one."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)
        changed()  # what the block wrote is not what the page remembers


def active() -> bool:
    reads = _current.get()
    return reads is not None and not reads.closed


def read_through(key: tuple[Any, ...], read: Callable[[], Any]) -> Any:
    """`read()`, or what it answered earlier for `key` while this page was being built."""
    reads = _current.get()
    if reads is None:
        return read()
    while True:
        with reads.lock:
            if reads.closed:
                break
            if key in reads.values:
                # A copy: the caller may change the dict or list it is given.
                return copy.copy(reads.values[key])
            waiting = reads.pending.get(key)
            mine = _Pending()
            generation = reads.generation
            if waiting is None:
                reads.pending[key] = mine
        if waiting is None:
            try:
                value = read()
            except BaseException:
                with reads.lock:
                    reads.pending.pop(key, None)
                mine.done.set()
                raise
            with reads.lock:
                reads.pending.pop(key, None)
                if not reads.closed and reads.generation == generation:
                    reads.values[key] = value
                    mine.kept = True
            mine.done.set()
            return copy.copy(value)
        waiting.done.wait()
        if not waiting.kept:
            # The other read failed or was overtaken by a change: read for ourselves.
            return read()
    return read()


def changed(key: str | None = None) -> None:
    """The store is about to be changed from this page: forget what was read from `key`
    (every key, when the change names several)."""
    reads = _current.get()
    if reads is None:
        return
    with reads.lock:
        reads.generation += 1
        if key is None:
            reads.values.clear()
            return
        for named in [named for named in reads.values if _touches(named, key)]:
            del reads.values[named]


def _touches(named: tuple[Any, ...], key: str) -> bool:
    """Whether a remembered read (`read_key`) read `key`."""
    target = named[1]
    if isinstance(target, str):
        return target == key
    return any(part[0] == key for part in target)


def _freeze(value: Any) -> Any:
    if isinstance(value, list | tuple):
        return tuple(_freeze(item) for item in value)
    return value


def read_key(name: str, key: Any, args: tuple[Any, ...]) -> tuple[Any, ...] | None:
    """The name a remembered read goes under, or None for one that cannot be named."""
    try:
        frozen = (name, _freeze(key), _freeze(args))
        hash(frozen)
    except TypeError:
        return None
    return frozen
