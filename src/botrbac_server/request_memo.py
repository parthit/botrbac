"""What one request may remember: a person's stored Drive sign-in, and which allowlists it
already read a second time.

A tool call that walks a folder chain makes several Drive calls, and a dashboard page
asks "is Drive connected?" in several places. Within one request the first answer is
reused, so the stored sign-in is read and decrypted once.

Rules this module keeps:

- The memo lives exactly as long as one request. `RequestMemoMiddleware` makes a new,
  empty one when a request starts and empties it when the request ends. It is held in a
  context variable, never on a module, a client object or anything else a warm instance
  keeps between requests, so the next request always reads the store again.
- Outside a request (no middleware ran) nothing is remembered: `recall` just reads.
- Of what is stored, only the Drive sign-in goes through here. For an allowlist it is only
  noted that a refusal had it read again, never what it said. The allowlist and scope check, the
  role check, pairings, and the bearer token and its grant are read as they always were.
- Keys carry the account, so one request can never hand one person's sign-in to another.
- Writing or removing a sign-in calls `forget`, so the request that changed it reads the
  new value.

- A memo is closed when its request ends. Anything that still holds that request's
  context afterwards (a worker thread that outlives it) reads straight through and
  stores nothing, so a finished request's memo can never serve a later call.

This assumes what server.py does today: `/mcp` runs a stateless session manager inside
each request, so every tool call runs under its own request's context. The closed flag
keeps the promise even if a longer-lived session were ever started under one request's
context and went on handling later calls.

The trade-off, accepted on purpose: a request already running when its person
disconnects Drive finishes with the sign-in it started with.
"""

import threading
from collections.abc import Callable, Hashable
from contextvars import ContextVar
from typing import Any, cast

from starlette.types import ASGIApp, Receive, Scope, Send

# What kind of thing a key is for; the first part of every key.
DRIVE_SIGN_IN = "drive_sign_in"
LIST_READ_AGAIN = "list_read_again"


class _Memo:
    def __init__(self) -> None:
        self.values: dict[tuple[Hashable, ...], Any] = {}
        # One request's reads may run on several threads at once (the nav badges do).
        self.lock = threading.RLock()
        # Set when the request ends: from then on nothing is read from or kept in it.
        self.closed = False


_current: ContextVar[_Memo | None] = ContextVar("request_memo", default=None)


def recall[T](
    key: tuple[Hashable, ...], read: Callable[[], T], *, keep: Callable[[T], bool] | None = None
) -> T:
    """`read()`, or what it answered earlier in this same request for `key`.

    `keep` says whether an answer may be remembered (default: any answer)."""
    memo = _current.get()
    if memo is None:
        return read()
    with memo.lock:
        if not memo.closed:
            if key in memo.values:
                return cast(T, memo.values[key])
            value = read()
            if keep is None or keep(value):
                memo.values[key] = value
            return value
    # The request this memo belonged to is over: read, and keep nothing.
    return read()


def first(key: tuple[Hashable, ...]) -> bool:
    """Whether this request asks for `key` for the first time. Always, outside a request."""
    asked: list[bool] = []
    recall(key, lambda: asked.append(True))
    return bool(asked)


def forget(kind: str) -> None:
    """Drop everything of one kind from this request's memo (after a write)."""
    memo = _current.get()
    if memo is None:
        return
    with memo.lock:
        # Nothing to drop once closed: a closed memo is empty and stays empty.
        for key in [key for key in memo.values if key and key[0] == kind]:
            del memo.values[key]


class RequestMemoMiddleware:
    """Gives each HTTP request its own empty memo and takes it away afterwards."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        memo = _Memo()
        token = _current.set(memo)
        try:
            await self.app(scope, receive, send)
        finally:
            _current.reset(token)
            # A worker thread that outlives the request holds a copy of the context;
            # it must not find anything left in it, nor leave anything there later.
            with memo.lock:
                memo.closed = True
                memo.values.clear()
