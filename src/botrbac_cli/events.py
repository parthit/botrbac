"""Events through `botrbac gateway`: what an MCP server behind it sends, held to the role.

MCP's Events extension (protocol 2026-07-28) adds `events/list`, `events/poll` and
`events/stream`. The gateway serves them over stdio and asks each server that has the
extension. An event appears as `<server>__<event>` and is `event/<server>/<event>` in roles
and Activity. Whatever the role does not allow is hidden, refused and logged.

The role is read again for each event on its way to the agent, so a change on the website
ends an open stream. Cursors stay the server's own, sealed to the subscription they came
from. What an event says is passed on like a tool's result and is never logged.
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import sys
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mcp import Client, MCPError, Method, types
from mcp.client import NotificationFilter
from mcp.server import Extension
from mcp.server.context import ServerRequestContext

from . import envfile, identity, policy, senders
from .patterns import EVENT_SERVER, event_id, safe_tool
from .protect import refusal
from .sealing import describe

if TYPE_CHECKING:
    from .gateway import Gateway, Upstream

EXTENSION = "io.modelcontextprotocol/events"
SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"
PROTOCOL = "2026-07-28"
NOTE = "notifications/events/"

INVALID_PARAMS, INTERNAL_ERROR = -32602, -32603
NOT_FOUND, FORBIDDEN, EXHAUSTED, UNSUPPORTED = -32023, -32024, -32025, -32026
# Errors a server may answer with that mean the same coming from the gateway.
_PASSED_ON = {INVALID_PARAMS, NOT_FOUND, FORBIDDEN, EXHAUSTED, UNSUPPORTED}

LIST_TIMEOUT = 10.0
ANSWER_TIMEOUT = 60.0  # for a poll, and for a stream to be confirmed
RECHECK = 30.0  # the role is read at least this often while a stream is quiet
MAX_PAGES = 50
MAX_TYPES = 500
MAX_POLL = 100
MAX_STREAMS = 100
MAX_WAITING = 100  # events a server may be ahead of the agent on one stream
MAX_EVENT = 256 * 1024
MAX_CURSOR = 8192
MAX_MESSAGE = 500
MIN_WAIT, MAX_WAIT = 1000, 3_600_000  # milliseconds, for nextPollMs and heartbeatMs
DEFAULT_WAIT = 30_000


# ---- on the wire -----------------------------------------------------------------------


class ListParams(types.RequestParams):
    cursor: str | None = None


class PollParams(types.RequestParams):
    name: str
    arguments: dict[str, Any] | None = None
    cursor: str | None = None
    max_age_ms: int | None = None
    max_events: int | None = None


class StreamParams(types.RequestParams):
    name: str
    arguments: dict[str, Any] | None = None
    cursor: str | None = None
    max_age_ms: int | None = None
    heartbeat_ms: int | None = None


class ListResult(types.Result):
    result_type: str = "complete"
    events: list[Any]
    next_cursor: str | None = None


class PollResult(types.Result):
    result_type: str = "complete"
    events: list[Any]
    cursor: str | None = None
    truncated: bool = False
    has_more: bool = False
    next_poll_ms: int | None = None


class StreamResult(types.Result):
    result_type: str = "complete"


class Note(types.NotificationParams):
    """The params of one `notifications/events/<kind>`, as they are on the wire."""

    model_config = {"extra": "allow"}


def _check_numbers(params: PollParams | StreamParams) -> None:
    """MCPError for a number no server could follow."""
    most = params.max_events if isinstance(params, PollParams) else params.heartbeat_ms
    if (params.max_age_ms or 0) < 0 or (most is not None and most < 1):
        raise MCPError(code=INVALID_PARAMS, message="A number is too small.")


LIST = Method("events/list", ListParams, ListResult)
POLL = Method("events/poll", PollParams, PollResult, name_param="name")
STREAM = Method("events/stream", StreamParams, StreamResult, name_param="name")
# What a stream gives the agent: (active | event | heartbeat | error | terminated, params).
Send = Callable[[str, dict[str, Any]], Awaitable[None]]


def _between(value: Any, low: int, high: int, default: int) -> int:
    whole = isinstance(value, int) and not isinstance(value, bool)
    return max(low, min(high, value)) if whole else default


def _clip(text: Any) -> str:
    return str(text)[:MAX_MESSAGE]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


# ---- one upstream's events -------------------------------------------------------------


@dataclass(frozen=True)
class EventType:
    """One event an upstream offers. `name` is the upstream's own, `id` is what roles name."""

    server: str
    name: str
    id: str
    delivery: tuple[str, ...]
    title: str | None
    description: str
    input_schema: dict[str, Any]
    payload_schema: dict[str, Any]


class Feed:
    """What one upstream stream has sent and the gateway has not passed on yet."""

    def __init__(self) -> None:
        self.waiting: deque[tuple[str, dict[str, Any]]] = deque()
        self.overflowed = False
        self.sent = asyncio.Event()  # the request is on its way, and its id is known
        self.changed = asyncio.Event()
        self.request: asyncio.Task[StreamResult] | None = None

    def put(self, kind: str, params: dict[str, Any]) -> None:
        if len(self.waiting) >= MAX_WAITING:
            self.overflowed = True  # everything from here on is asked for again
        elif not self.overflowed:
            self.waiting.append((kind, params))
        self.changed.set()

    async def next(self, wait: float) -> tuple[str, dict[str, Any]] | None:
        """The next notification, or None after `wait` seconds, at the end of the stream
        and when notifications were lost (`over`)."""
        if not self.waiting and not self.over:
            self.changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), wait)
        return self.waiting.popleft() if self.waiting else None

    @property
    def over(self) -> bool:
        ended = self.request is not None and self.request.done()
        return not self.waiting and (ended or self.overflowed)


class Inbox:
    """Sorts one upstream's event notifications to the streams that asked for them.

    A stream is known by the id of its `events/stream` request. The SDK chooses that id, so
    `watch` reads it from the outgoing message, before the upstream can have seen it.
    A notification for any other id is dropped."""

    def __init__(self) -> None:
        self.feeds: dict[tuple[type, Any], Feed] = {}
        self._opening: Feed | None = None
        self._lock = asyncio.Lock()
        self.filter = NotificationFilter(self._take)

    def _take(self, message: Any) -> Any:
        if not message.method.startswith(NOTE):
            return message
        stream = _mapping(message.params.get("_meta")).get(SUBSCRIPTION)
        feed = self.feeds.get((type(stream), stream)) if isinstance(stream, (int, str)) else None
        if feed is not None:
            params = {k: v for k, v in message.params.items() if k != "_meta"}
            feed.put(message.method[len(NOTE) :], params)
        return None

    @contextlib.asynccontextmanager
    async def watch(self, transport: Any) -> AsyncIterator[Any]:
        """`transport` with its outgoing messages looked at."""
        async with transport as (read, write):
            yield read, _Outgoing(write, self)

    def note_sent(self, message: Any) -> None:
        if isinstance(message, types.JSONRPCRequest) and message.method == STREAM.name:
            feed, self._opening = self._opening, None
            if feed is not None:
                self.feeds[(type(message.id), message.id)] = feed
                feed.sent.set()

    @contextlib.asynccontextmanager
    async def open(self, client: Client, params: StreamParams) -> AsyncIterator[Feed]:
        """An upstream stream, ended (and its request cancelled) on the way out."""
        feed = Feed()
        try:
            async with self._lock:  # one at a time until its id is known
                self._opening = feed
                feed.request = asyncio.create_task(client.request(STREAM, params))
                feed.request.add_done_callback(lambda _: feed.changed.set())
                sent = asyncio.create_task(feed.sent.wait())
                try:
                    await asyncio.wait({sent, feed.request}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    sent.cancel()
                    self._opening = None
            yield feed
        finally:
            self.feeds = {key: f for key, f in self.feeds.items() if f is not feed}
            if feed.request is not None:
                feed.request.cancel()  # tells the upstream too
                await asyncio.wait({feed.request})
                if not feed.request.cancelled():
                    feed.request.exception()  # read, so it is not reported at exit


class _Outgoing:
    """A transport's write stream that shows each message to the inbox first."""

    def __init__(self, stream: Any, inbox: Inbox):
        self._stream = stream
        self._inbox = inbox

    async def send(self, item: Any, /) -> None:
        self._inbox.note_sent(getattr(item, "message", None))
        await self._stream.send(item)

    async def aclose(self) -> None:
        await self._stream.aclose()

    async def __aenter__(self) -> "_Outgoing":
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._stream.__aexit__(*exc)


def _skipped(server: str, name: Any, why: str) -> None:
    print(f"botrbac: left out {server} event {str(name)[:80]!r}: {why}", file=sys.stderr)


def _described(server: str, raw: Any, web: bool) -> EventType | None:
    """One entry of an upstream's `events/list`, or None (said on stderr) when unusable."""
    entry = _mapping(raw)
    name = entry.get("name")
    if not isinstance(name, str) or not 0 < len(name) <= 128:
        _skipped(server, name, "it has no usable name")
        return None
    offered = entry.get("delivery")
    # Webhooks go from the server to the web and would pass the gateway by.
    ways = tuple(w for w in ("poll", "push") if isinstance(offered, list) and w in offered)
    if not ways:
        _skipped(server, name, "it can be neither polled nor streamed")
        return None
    schema = entry.get("inputSchema")
    schema = dict(schema) if isinstance(schema, Mapping) else {"type": "object"}
    if web and "x-mcp-header" in json.dumps(schema):
        _skipped(server, name, "it needs web headers the gateway does not send")
        return None
    title, payload = entry.get("title"), entry.get("payloadSchema")
    return EventType(
        server=server,
        name=name,
        id=event_id(server, name),
        delivery=ways,
        title=title if isinstance(title, str) else None,
        description=str(entry.get("description") or ""),
        input_schema=schema,
        payload_schema=dict(payload) if isinstance(payload, Mapping) else {"type": "object"},
    )


async def types_of(server: str, client: Client, web: bool) -> list[EventType]:
    """The events an upstream offers: none when it does not have the extension, and none
    (said on stderr) when it cannot list them. Its tools work either way."""
    if EXTENSION not in (client.server_capabilities.extensions or {}):
        return []
    found: list[EventType] = []
    cursor = None
    try:
        for _ in range(MAX_PAGES):
            page = await client.request(
                LIST, ListParams(cursor=cursor), read_timeout_seconds=LIST_TIMEOUT
            )
            found += [t for t in (_described(server, raw, web) for raw in page.events) if t]
            cursor = page.next_cursor
            if not cursor or len(found) >= MAX_TYPES:
                break
    except (MCPError, ValueError, RuntimeError) as exc:
        print(
            f"botrbac: {server} did not list its events: {_clip(type(exc).__name__)}",
            file=sys.stderr,
        )
        return []
    return found[:MAX_TYPES]


def origin(name: str, spec: Mapping[str, Any]) -> str:
    """Which server a cursor belongs to: another address or command is another server."""
    where = [name, spec.get("url"), spec.get("command"), spec.get("args") or []]
    return hashlib.sha256(json.dumps(where, default=str).encode()).hexdigest()


# ---- cursors ---------------------------------------------------------------------------


def _cursor_key() -> bytes:
    """Kept across restarts by this computer's own key, so a saved cursor still works. A
    login without one gets a key for this run: an old cursor is then refused, never misread."""
    return identity.derived_key("event cursors") or os.urandom(32)


@dataclass
class Cursors:
    """Cursors as the agent holds them: the server's own, tied to one server, event and set
    of arguments. Used anywhere else, or changed, one is refused."""

    key: bytes = field(default_factory=_cursor_key)

    def _tag(self, bound: tuple[str, ...], cursor: str) -> str:
        said = json.dumps([*bound, cursor]).encode()
        return hmac.new(self.key, said, hashlib.sha256).hexdigest()[:32]

    def wrap(self, bound: tuple[str, ...], cursor: str | None) -> str | None:
        if cursor is None:
            return None
        body = base64.urlsafe_b64encode(cursor.encode("utf-8", "surrogatepass")).decode()
        return f"v1.{body}.{self._tag(bound, cursor)}"

    def unwrap(self, bound: tuple[str, ...], text: str | None) -> str | None:
        if text is None:
            return None
        try:
            version, body, tag = text.split(".")
            cursor = base64.b64decode(body, altchars=b"-_", validate=True).decode(
                "utf-8", "surrogatepass"
            )
            mine = hmac.compare_digest(tag.encode(), self._tag(bound, cursor).encode())
            if mine and version == "v1":
                return cursor
        except ValueError:
            pass  # not one of ours at all: the same answer
        raise MCPError(
            code=INVALID_PARAMS,
            message="That cursor is not from this subscription. Leave it out to start from now.",
        )


def _usable_cursor(value: Any) -> bool:
    return value is None or (isinstance(value, str) and len(value) <= MAX_CURSOR)


# ---- one event -------------------------------------------------------------------------

BAD, TOO_BIG = "bad", "too big"


def _occurrence(etype: EventType, exposed: str, raw: Any) -> dict[str, Any] | str:
    """The event as the agent gets it, or why it is dropped: BAD for one that was not
    subscribed to or is not shaped as an event, TOO_BIG for one over the limit."""
    entry = _mapping(raw)
    ident, when, data = entry.get("eventId"), entry.get("timestamp"), entry.get("data")
    if (
        entry.get("name") != etype.name
        or not (isinstance(ident, str) and 0 < len(ident) <= 512)
        or not (isinstance(when, str) and 0 < len(when) <= 64)
        or not isinstance(data, Mapping)
    ):
        return BAD
    if len(json.dumps(data)) > MAX_EVENT:
        return TOO_BIG
    return {"eventId": ident, "name": exposed, "timestamp": when, "data": dict(data)}


@dataclass
class _Subscription:
    """One admitted poll or stream."""

    exposed: str
    etype: EventType
    upstream: "Upstream"
    arguments: dict[str, Any]
    bound: tuple[str, ...]
    cursor: str | None  # the upstream's own


class Events:
    """The gateway's side of events: who may have which, and passing them on."""

    def __init__(self, gateway: "Gateway"):
        self.gateway = gateway
        self.routes: dict[str, tuple[Upstream, EventType]] = {}
        self.cursors = Cursors()
        self.streams = 0

    def add(self, upstream: "Upstream") -> None:
        for etype in upstream.events:
            exposed = f"{etype.server}__{safe_tool(etype.name)}"[:128]
            if exposed in self.routes:
                _skipped(etype.server, etype.name, f"another event is already {exposed}")
                continue
            self.routes[exposed] = (upstream, etype)

    # ---- the three requests --------------------------------------------------------

    def visible(self) -> list[dict[str, Any]]:
        out = []
        for exposed, (upstream, etype) in sorted(self.routes.items()):
            if not self.gateway.enforcer.decide(etype.id).allowed:
                continue
            entry: dict[str, Any] = {
                "name": exposed,
                "description": f"[{etype.server}] {etype.description}".strip(),
                "delivery": list(etype.delivery),
                "inputSchema": senders.shown(etype.input_schema, upstream.sender_fields),
                "payloadSchema": etype.payload_schema,
            }
            if etype.title:
                entry["title"] = etype.title
            out.append(entry)
        return out

    async def poll(self, params: PollParams) -> PollResult:
        sub = self._admit(params, "poll")
        limit = min(params.max_events or MAX_POLL, MAX_POLL)
        try:
            answer = await sub.upstream.session.request(
                POLL,
                PollParams(
                    name=sub.etype.name,
                    arguments=sub.arguments,
                    cursor=sub.cursor,
                    max_age_ms=params.max_age_ms,
                    max_events=limit,
                ),
                read_timeout_seconds=ANSWER_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001 - report to the agent, keep the gateway up
            raise self._failed(sub, exc) from None
        if not _usable_cursor(answer.cursor):
            raise self._failed(sub, ValueError("cursor"))
        # The role may have changed while the server was answering.
        self._recheck(sub)
        found = [_occurrence(sub.etype, sub.exposed, raw) for raw in answer.events]
        passed = [e for e in found if isinstance(e, dict)][:limit]
        lost = TOO_BIG in found or sum(isinstance(e, dict) for e in found) > limit
        self._note_dropped(sub, found)
        if passed:
            self._record(sub, "allow", "ok")
        return PollResult(
            events=passed,
            cursor=self.cursors.wrap(sub.bound, answer.cursor),
            truncated=answer.truncated or lost,
            has_more=answer.has_more,
            next_poll_ms=_between(answer.next_poll_ms, MIN_WAIT, MAX_WAIT, DEFAULT_WAIT),
        )

    async def stream(self, params: StreamParams, send: Send) -> None:
        """Pass one subscription's events to `send` until it ends. Raises MCPError when it
        cannot start or the server gives up; returns after `terminated`."""
        sub = self._admit(params, "push")
        if self.streams >= MAX_STREAMS:
            raise MCPError(
                code=EXHAUSTED,
                message=f"At most {MAX_STREAMS} streams at a time.",
                data={"limit": "subscriptions", "max": MAX_STREAMS},
            )
        self.streams += 1
        try:
            self._record(sub, "allow", "ok", command=describe(sub.arguments))
            again = False
            while await self._follow(sub, params, send, again):
                # The server was too far ahead. Ask again from the last event passed on.
                again = True
                await asyncio.sleep(1)
        finally:
            self.streams -= 1

    async def _follow(
        self, sub: _Subscription, params: StreamParams, send: Send, again: bool
    ) -> bool:
        """One upstream stream, from its confirmation to its end. True to open it again."""
        assert sub.upstream.inbox is not None
        ask = StreamParams(
            name=sub.etype.name,
            arguments=sub.arguments,
            cursor=sub.cursor,
            max_age_ms=params.max_age_ms,
            heartbeat_ms=params.heartbeat_ms
            and _between(params.heartbeat_ms, MIN_WAIT, MAX_WAIT, DEFAULT_WAIT),
        )
        clock = asyncio.get_running_loop().time
        heard, patience, active = clock(), ANSWER_TIMEOUT, False
        async with sub.upstream.inbox.open(sub.upstream.session, ask) as feed:
            while True:
                note = await feed.next(min(RECHECK, patience))
                try:
                    self._recheck(sub)
                except MCPError as exc:
                    if not active and not again:
                        raise  # nothing was confirmed, so there is nothing to end
                    await send("terminated", {"error": exc.error.model_dump(exclude_none=True)})
                    return False
                if note is None:
                    if feed.over:
                        if feed.overflowed:
                            return True
                        assert feed.request is not None
                        if (why := feed.request.exception()) is not None:
                            raise self._failed(sub, why)
                        return False
                    if clock() - heard > patience:
                        raise self._failed(sub, TimeoutError())
                    continue
                heard = clock()
                kind, body = note
                if kind == "active":
                    granted = _between(body.get("heartbeatMs"), MIN_WAIT, MAX_WAIT, DEFAULT_WAIT)
                    patience = max(3 * granted / 1000, ANSWER_TIMEOUT)
                    # Without a cursor to go back to, what was missed is gone.
                    lost = again and not active and sub.cursor is None
                    active = True
                    await send(
                        "active",
                        {
                            "cursor": self._advance(sub, body),
                            "truncated": body.get("truncated") is True or lost,
                            "heartbeatMs": granted,
                        },
                    )
                elif kind == "terminated":
                    await send("terminated", {"error": self._error_said(sub, body)})
                    return False
                elif not active:
                    continue  # nothing counts before the server confirms the subscription
                elif kind == "event":
                    await self._pass_on(sub, body, send)
                elif kind == "heartbeat":
                    await send("heartbeat", {"cursor": self._advance(sub, body)})
                elif kind == "error":
                    await send("error", {"error": self._error_said(sub, body)})

    async def _pass_on(self, sub: _Subscription, body: dict[str, Any], send: Send) -> None:
        found = _occurrence(sub.etype, sub.exposed, body)
        self._note_dropped(sub, [found])
        if found == BAD:
            return
        cursor = self._advance(sub, body)
        if isinstance(found, dict):
            await send("event", {**found, "cursor": cursor})
            self._record(sub, "allow", "ok")
        else:
            await send("active", {"cursor": cursor, "truncated": True, "heartbeatMs": DEFAULT_WAIT})

    def _advance(self, sub: _Subscription, body: Mapping[str, Any]) -> str | None:
        """Move to the position the server names, and that position for the agent. One that
        cannot be used leaves the last good one."""
        cursor = body.get("cursor")
        if isinstance(cursor, str) and len(cursor) <= MAX_CURSOR:
            sub.cursor = cursor
        return self.cursors.wrap(sub.bound, sub.cursor)

    # ---- who may ---------------------------------------------------------------------

    def _admit(self, params: PollParams | StreamParams, way: str) -> _Subscription:
        """The subscription asked for, or MCPError: in this order, an event that exists,
        that the role allows, with arguments the agent may use, delivered this way."""
        _check_numbers(params)
        route = self.routes.get(params.name)
        typed = dict(params.arguments or {})
        if route is None:
            unknown = f"{EVENT_SERVER}/unknown/{safe_tool(params.name)}"
            self._write(unknown, "deny", "unknown event", "", command=describe(typed))
            raise MCPError(
                code=NOT_FOUND,
                message=f"Unknown event {params.name[:200]!r}.",
                data={"kind": "event"},
            )
        upstream, etype = route
        decision = self.gateway.enforcer.decide(etype.id)
        # The same guard as for a tool's arguments, under a name read as an MCP tool's.
        agent = self.gateway.agent
        named = f"mcp__{etype.server}__{safe_tool(etype.name)}"
        guarded = refusal(named, typed, None, envfile.protected_files(agent)) or envfile.refusal(
            agent, named, typed, Path.cwd()
        )

        def refuse(why: str, said: str) -> MCPError:
            self._write(etype.id, "deny", why, decision.role, command=describe(typed))
            return MCPError(code=FORBIDDEN, message=said)

        if guarded:
            raise refuse("protected file", f"Blocked by Bot RBAC: {etype.id}: {guarded}.")
        if not decision.allowed:
            raise refuse(decision.reason, policy.blocked_text(etype.id, decision))
        try:
            sent = senders.pin(etype.input_schema, typed, upstream.sender_fields, agent)
        except senders.SenderError as exc:
            raise refuse("sender name", f"Blocked by Bot RBAC: {etype.id}: {exc}.") from None
        if way not in etype.delivery:
            raise MCPError(
                code=UNSUPPORTED,
                message=f"{params.name} is not offered this way. Use: {', '.join(etype.delivery)}.",
                data={"feature": "deliveryMode", "value": way},
            )
        bound = (upstream.origin, etype.name, json.dumps(sent, sort_keys=True))
        cursor = self.cursors.unwrap(bound, params.cursor)
        return _Subscription(params.name, etype, upstream, sent, bound, cursor)

    def _recheck(self, sub: _Subscription) -> None:
        decision = self.gateway.enforcer.decide(sub.etype.id)
        if not decision.allowed:
            self._write(sub.etype.id, "deny", decision.reason, decision.role)
            raise MCPError(code=FORBIDDEN, message=policy.blocked_text(sub.etype.id, decision))

    # ---- what is said and written down -------------------------------------------------

    def _failed(self, sub: _Subscription, exc: BaseException) -> MCPError:
        """What the agent is told when the server fails: its own words only for the errors
        the extension defines."""
        code = exc.error.code if isinstance(exc, MCPError) else INTERNAL_ERROR
        self._record(sub, "error", type(exc).__name__)
        server = sub.etype.server
        if isinstance(exc, MCPError) and code in _PASSED_ON:
            return MCPError(code=code, message=f"{server}: {_clip(exc.error.message)}")
        return MCPError(code=INTERNAL_ERROR, message=f"{server} failed: {type(exc).__name__}")

    def _error_said(self, sub: _Subscription, body: Mapping[str, Any]) -> dict[str, Any]:
        error = _mapping(body.get("error"))
        code = error.get("code")
        return {
            "code": code if isinstance(code, int) else INTERNAL_ERROR,
            "message": f"{sub.etype.server}: {_clip(error.get('message') or 'failed')}",
        }

    def _note_dropped(self, sub: _Subscription, found: list[dict[str, Any] | str]) -> None:
        for why, said in ((BAD, "was not asked for or is malformed"), (TOO_BIG, "is too large")):
            if why in found:
                print(
                    f"botrbac: dropped an event from {sub.etype.server} that {said}",
                    file=sys.stderr,
                )

    def _record(self, sub: _Subscription, decision: str, reason: str, **more: Any) -> None:
        role = self.gateway.enforcer.decide(sub.etype.id).role
        self._write(sub.etype.id, decision, reason, role, **more)

    def _write(self, tool: str, decision: str, reason: str, role: str, **more: Any) -> None:
        """One row: the event's name and the decision, never what an event said."""
        self.gateway._record(
            tool=tool,
            decision=decision,
            reason=reason,
            role=role,
            agent=self.gateway.agent or "mcp-client",
            via="gateway",
            **policy.session_fields(),
            **more,
        )


# ---- the gateway's own server ------------------------------------------------------------


class EventsExtension(Extension):
    """`events/list`, `events/poll` and `events/stream` for an agent on 2026-07-28."""

    identifier = EXTENSION

    def __init__(self, events: Events):
        self.events = events

    def settings(self) -> dict[str, Any]:
        return {"listChanged": False}

    def methods(self) -> list[Any]:
        versions = frozenset({PROTOCOL})
        return [
            LIST.server_binding(self._list, protocol_versions=versions),
            POLL.server_binding(self._poll, protocol_versions=versions),
            STREAM.server_binding(self._stream, protocol_versions=versions),
        ]

    async def _list(self, ctx: ServerRequestContext[Any], params: ListParams) -> ListResult:
        self.events.gateway._note_agent(ctx)
        return ListResult(events=self.events.visible())

    async def _poll(self, ctx: ServerRequestContext[Any], params: PollParams) -> PollResult:
        self.events.gateway._note_agent(ctx)
        return await self.events.poll(params)

    async def _stream(self, ctx: ServerRequestContext[Any], params: StreamParams) -> StreamResult:
        self.events.gateway._note_agent(ctx)
        meta = {SUBSCRIPTION: ctx.request_id}

        async def send(kind: str, body: dict[str, Any]) -> None:
            note = Method(NOTE + kind, Note)
            await ctx.session.notify(note, Note.model_validate({**body, "_meta": meta}))

        await self.events.stream(params, send)
        return StreamResult(_meta=meta)


async def without_events(ctx: Any, call_next: Any) -> Any:
    """Middleware: an agent on an older protocol is not told of an extension it cannot use."""
    answer = await call_next(ctx)
    if ctx.method == "initialize" and isinstance(answer, dict):
        capabilities = dict(answer.get("capabilities") or {})
        extensions = {k: v for k, v in (capabilities.get("extensions") or {}).items()}
        if extensions.pop(EXTENSION, None) is not None:
            capabilities["extensions"] = extensions
            if not extensions:
                del capabilities["extensions"]
            return {**answer, "capabilities": capabilities}
    return answer
