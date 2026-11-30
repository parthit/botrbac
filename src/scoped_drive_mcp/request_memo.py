"""What one request may remember: a person's stored Drive sign-in, and nothing else.

A tool call that walks a folder chain makes several Drive calls, and a dashboard page
asks "is Drive connected?" in several places. Each used to read (and decrypt) the stored
sign-in again. Within ONE request the first answer is now reused.

Rules this module keeps:

- The memo lives exactly as long as one request. `RequestMemoMiddleware` makes a new,
  empty one when a request starts and empties it when the request ends. It is held in a
  context variable, never on a module, a client object or anything else a warm instance
  keeps between requests, so the next request always reads the store again.
- Outside a request (no middleware ran) nothing is remembered: `recall` just reads.
- Only the stored Drive sign-in goes through here. The allowlist and scope check, the
  role check, pairings, and the bearer token and its grant are read as they always were.
- Keys carry the account, so one request can never hand one person's sign-in to another.
- Writing or removing a sign-in calls `forget`, so the request that changed it reads the
  new value.

The trade-off, accepted on purpose: a request already running when its person
disconnects Drive finishes with the sign-in it started with.
"""

import threading
from collections.abc import Callable, Hashable
from contextvars import ContextVar
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

# What kind of thing a key is for; the first part of every key.
DRIVE_SIGN_IN = "drive_sign_in"


class _Memo:
    def __init__(self) -> None:
        self.values: dict[tuple[Hashable, ...], Any] = {}
        # One request's reads may run on several threads at once (the nav badges do).
        self.lock = threading.RLock()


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
        if key in memo.values:
            return memo.values[key]  # type: ignore[no-any-return]
        value = read()
        if keep is None or keep(value):
            memo.values[key] = value
        return value


def forget(kind: str) -> None:
    """Drop everything of one kind from this request's memo (after a write)."""
    memo = _current.get()
    if memo is None:
        return
    with memo.lock:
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
            # it must not find anything left in it.
            with memo.lock:
                memo.values.clear()
