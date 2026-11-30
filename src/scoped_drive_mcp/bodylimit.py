"""A cap on request bodies, enforced before and while they are read.

A hosting platform may cap request bodies itself (Vercel refuses more than 4.5 MB), but
the app also runs under plain uvicorn, where nothing does. Each route then read whatever
it was sent: a JSON or form body is held in memory while it is parsed.

`BodyLimitMiddleware` gives every path a limit. A request whose Content-Length says more
is answered 413 before any of it is read. A body with no (or a wrong) Content-Length is
counted as it streams; past the limit the app is told the client went away and whatever
it answers is replaced by the same 413.
"""

import json
from collections.abc import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

# What a path gets when nothing below names it: dashboard forms and small JSON bodies.
DEFAULT_LIMIT = 1024 * 1024
# The device-flow endpoints take a handful of short fields from callers nobody has
# signed in yet.
SMALL_LIMIT = 64 * 1024

LimitFor = Callable[[str], int]


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, limit_for: LimitFor):
        self.app = app
        self.limit_for = limit_for

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        limit = self.limit_for(str(scope.get("path") or ""))
        declared = _content_length(scope)
        if declared is not None and declared > limit:
            await _too_large(send)
            return

        seen = 0
        over = False
        started = False

        async def counted() -> Message:
            nonlocal seen, over
            if over:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body") or b"")
                if seen > limit:
                    over = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded(message: Message) -> None:
            nonlocal started
            if over and not started:
                # Whatever the app made of the cut-off body is not sent.
                if message["type"] == "http.response.start":
                    started = True
                    await _too_large(send)
                return
            if over:
                # The app began answering before the body went over the limit, so the
                # status line is already with the client and cannot become a 413. The
                # rest of that answer is dropped: the client sees a response cut short,
                # never one built from a body past the limit. No route here answers
                # before it has read its body (each one reads and parses first, and an
                # answer sent without reading, such as a 401, never pulls the body at
                # all), so this is a backstop for a route that one day streams.
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted, guarded)
        except Exception:
            if not over:
                raise
            # The app gave up on the cut-off body without answering.
            if not started:
                started = True
                await _too_large(send)
            return
        if over and not started:
            await _too_large(send)


def _content_length(scope: Scope) -> int | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _too_large(send: Send) -> None:
    body = json.dumps({"error": "request_too_large"}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
