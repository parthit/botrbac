"""`io.modelcontextprotocol/events` on `/mcp`: which events there are, polling for them, and
asking for them at a web address. Push is not offered: it would hold a connection open.

The SDK checks nothing about who calls an extension's methods, so each one here asks
`current_principal` first, by the same rule as the tool that reads the event (policy.py).
"""

from collections.abc import Sequence
from typing import Any

import anyio.to_thread
from mcp import MCPError, Method
from mcp.server.extension import Extension, MethodBinding
from mcp.types import INVALID_PARAMS, RequestParams, Result
from pydantic import BaseModel, Field

from ..audit import app_tag, audit
from ..auth import Principal, current_principal
from ..policy import PermissionDeniedError, check_permission, closed_now
from .feature import Events
from .log import (
    EVENTS,
    POLL_QUIET_MS,
    SEEN_EVERY,
    BadCursorError,
    Batch,
    Place,
    canonical,
    listener_tag,
    may_receive,
)
from .webhooks import MAX_PER_APP, SubscribeError

# The extension's error codes.
NOT_FOUND = -32023
FORBIDDEN = -32024
EXHAUSTED = -32025
UNSUPPORTED = -32026
CALLBACK = -32027

MAX_EVENTS = 100
_DEFAULT_EVENTS = 50
_CURSOR = Field(default=None, max_length=4096)
_NO_ARGUMENTS = {"type": "object", "properties": {}, "additionalProperties": False}


class ListParams(RequestParams):
    cursor: str | None = _CURSOR


class ListResult(Result):
    events: list[dict[str, Any]]
    result_type: str = Field(default="complete", alias="resultType")


class PollParams(RequestParams):
    name: str
    arguments: dict[str, Any] | None = None
    cursor: str | None = _CURSOR
    max_age_ms: int | None = Field(default=None, ge=0, alias="maxAgeMs")
    max_events: int | None = Field(default=None, ge=1, alias="maxEvents")


class PollResult(Result):
    events: list[dict[str, Any]]
    cursor: str
    truncated: bool
    has_more: bool = Field(alias="hasMore")
    next_poll_ms: int = Field(alias="nextPollMs")
    result_type: str = Field(default="complete", alias="resultType")


class Delivery(BaseModel):
    mode: str
    url: str | None = None
    secret: str | None = None


class SubscribeParams(RequestParams):
    name: str
    arguments: dict[str, Any] | None = None
    delivery: Delivery
    cursor: str | None = _CURSOR
    max_age_ms: int | None = Field(default=None, ge=0, alias="maxAgeMs")
    ttl_ms: int | None = Field(default=None, ge=0, alias="ttlMs")


class SubscribeResult(Result):
    id: str
    refresh_before: str = Field(alias="refreshBefore")
    cursor: str
    truncated: bool
    delivery_status: dict[str, Any] | None = Field(default=None, alias="deliveryStatus")
    result_type: str = Field(default="complete", alias="resultType")


class Where(BaseModel):
    url: str


class UnsubscribeParams(RequestParams):
    name: str
    arguments: dict[str, Any] | None = None
    delivery: Where


class UnsubscribeResult(Result):
    result_type: str = Field(default="complete", alias="resultType")


LIST = Method("events/list", ListParams, ListResult)
# `name_param`: on the new protocol the Mcp-Name header has to say the same event.
POLL = Method("events/poll", PollParams, PollResult, name_param="name")
SUBSCRIBE = Method("events/subscribe", SubscribeParams, SubscribeResult, name_param="name")
UNSUBSCRIBE = Method("events/unsubscribe", UnsubscribeParams, UnsubscribeResult, name_param="name")


class EventsExtension(Extension):
    identifier = "io.modelcontextprotocol/events"

    def __init__(self, events: Events) -> None:
        self.events = events

    def settings(self) -> dict[str, Any]:
        return {"listChanged": False}

    def methods(self) -> Sequence[MethodBinding]:
        return [
            LIST.server_binding(self.list),
            POLL.server_binding(self.poll),
            SUBSCRIBE.server_binding(self.subscribe),
            UNSUBSCRIBE.server_binding(self.unsubscribe),
        ]

    async def list(self, _ctx: Any, params: ListParams) -> ListResult:
        principal = _signed_in()
        if params.cursor:
            raise MCPError(INVALID_PARAMS, "events/list answers in one page: leave cursor out.")
        ways = ["poll"]
        if self.events.webhooks is not None and principal.grant_id is not None:
            ways.append("webhook")
        return ListResult(
            events=[_described(name, ways) for name in self.events.names_for(principal)]
        )

    async def poll(self, _ctx: Any, params: PollParams) -> PollResult:
        principal = await self._may(params.name, "events_poll")
        arguments = _arguments(params.arguments)
        return await anyio.to_thread.run_sync(self._poll, principal, params, arguments)

    def _poll(self, principal: Principal, params: PollParams, arguments: str) -> PollResult:
        log, name, email = self.events.log, params.name, str(principal.email)
        tag = listener_tag(principal)
        now = log.clock()
        place = self._place(email, tag, name, arguments, params.cursor)
        if closed_now(principal, EVENTS[name].tool) is not None and place is not None:
            # Outside its hours: what waits stays waiting, and so does the place before it.
            batch = Batch([], place.last, False, False, POLL_QUIET_MS, place.last)
        else:
            self.events.runner.before_poll(email, name, principal.grant_id)
            batch = log.read(
                email,
                name,
                tag,
                place,
                max_age=None if params.max_age_ms is None else params.max_age_ms / 1000,
                limit=min(params.max_events or _DEFAULT_EVENTS, MAX_EVENTS),
                with_person=may_receive(principal, "handoff.offered"),
            )
        seen = place.seen if place is not None else 0.0
        if now - seen >= SEEN_EVERY:
            log.note_listening(email, tag, name)
            seen = now
        return PollResult(
            events=[row.shown() for row in batch.events],
            cursor=log.cursor(email, tag, name, arguments, Place(batch.last, now, seen)),
            truncated=batch.truncated,
            hasMore=batch.more,
            nextPollMs=batch.next_poll_ms,
        )

    async def subscribe(self, _ctx: Any, params: SubscribeParams) -> SubscribeResult:
        webhooks = self.events.webhooks
        delivery = params.delivery
        arguments = _arguments(params.arguments)
        principal = await self._may(params.name, "events_subscribe")
        if principal.grant_id is None:
            await _refused(principal, "events_subscribe", params.name, "events_needs_app")
            raise MCPError(
                FORBIDDEN,
                "Only an app connected by signing in can subscribe. An API token can poll.",
            )
        if webhooks is None or delivery.mode != "webhook":
            raise MCPError(
                UNSUPPORTED,
                "This server delivers events by poll"
                + (" and webhook." if webhooks is not None else "."),
                {"feature": "delivery.mode", "value": delivery.mode[:40]},
            )
        if not delivery.url or not delivery.secret:
            raise MCPError(INVALID_PARAMS, "delivery needs a url and a secret.")
        place = self._place(
            str(principal.email), app_tag(principal.grant_id), params.name, arguments, params.cursor
        )
        try:
            answer = await anyio.to_thread.run_sync(
                lambda: webhooks.subscribe(
                    principal,
                    params.name,
                    str(delivery.url),
                    str(delivery.secret),
                    arguments=arguments,
                    place=place,
                    max_age=None if params.max_age_ms is None else params.max_age_ms / 1000,
                    ttl=None if params.ttl_ms is None else params.ttl_ms / 1000,
                )
            )
        except SubscribeError as exc:
            raise _error(exc) from None
        return SubscribeResult.model_validate(answer)

    async def unsubscribe(self, _ctx: Any, params: UnsubscribeParams) -> UnsubscribeResult:
        # Not refused when the event may no longer be heard of: ending is always allowed.
        principal = _signed_in()
        webhooks = self.events.webhooks
        if principal.grant_id is None or webhooks is None:
            raise MCPError(FORBIDDEN, "Only an app connected by signing in has subscriptions.")
        arguments = _arguments(params.arguments)
        ended = await anyio.to_thread.run_sync(
            webhooks.unsubscribe, principal, params.name, params.delivery.url, arguments
        )
        if not ended:
            raise MCPError(NOT_FOUND, "No such subscription.", {"kind": "subscription"})
        return UnsubscribeResult()

    async def _may(self, name: str, what: str) -> Principal:
        """The caller, once it may hear of this event."""
        principal = _signed_in()
        kind = EVENTS.get(name)
        if kind is None or not self.events.offered(kind.tool):
            raise MCPError(NOT_FOUND, "No such event. events/list shows them.", {"kind": "event"})
        if not may_receive(principal, name):
            await _refused(principal, what, name, "events_not_allowed")
            try:
                for tool in filter(None, (kind.tool, kind.acts)):
                    check_permission(principal, tool)
                why = "this event only goes to an app connected by signing in"
            except PermissionDeniedError as exc:
                why = str(exc)
            raise MCPError(FORBIDDEN, f"Not allowed: {why}.")
        return principal

    def _place(
        self, email: str, tag: str, name: str, arguments: str, cursor: str | None
    ) -> Place | None:
        if cursor is None:
            return None
        try:
            return self.events.log.place(email, tag, name, arguments, cursor)
        except BadCursorError:
            raise MCPError(
                INVALID_PARAMS,
                "That cursor is not one of this subscription. Leave it out to start from now.",
            ) from None


def _signed_in() -> Principal:
    principal = current_principal.get()
    if principal is None or not principal.email:
        raise MCPError(FORBIDDEN, "Not signed in.")
    return principal


def _arguments(arguments: dict[str, Any] | None) -> str:
    if arguments:
        raise MCPError(INVALID_PARAMS, "These events take no arguments.")
    return canonical(arguments)


async def _refused(principal: Principal, what: str, name: str, reason: str) -> None:
    await anyio.to_thread.run_sync(
        lambda: audit(
            tool=what,
            decision="deny",
            reason=reason,
            token_name=principal.token_name,
            role=str(principal.role),
            app=app_tag(principal.grant_id) if principal.grant_id else None,
            about=name,
        )
    )


def _error(exc: SubscribeError) -> MCPError:
    if exc.why == "host":
        return MCPError(FORBIDDEN, exc.text)
    if exc.why == "full":
        return MCPError(EXHAUSTED, exc.text, {"limit": "subscriptions", "max": MAX_PER_APP})
    if exc.why == "unreachable":
        return MCPError(CALLBACK, exc.text, {"reason": exc.reason})
    if exc.why == "retry":
        return MCPError(EXHAUSTED, exc.text, {"limit": "retry"})
    return MCPError(INVALID_PARAMS, exc.text)


def _described(name: str, ways: list[str]) -> dict[str, Any]:
    kind = EVENTS[name]
    return {
        "name": name,
        "title": kind.title,
        "description": f"{kind.description} Read it with {kind.tool}.",
        "delivery": ways,
        "inputSchema": _NO_ARGUMENTS,
        "payloadSchema": {
            "type": "object",
            "properties": {
                "type": {"const": name},
                "id": {"type": "string", "description": kind.id},
                "at": {"type": "string", "format": "date-time"},
            },
            "required": ["type", "id", "at"],
        },
    }
