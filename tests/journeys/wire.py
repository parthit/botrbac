"""`events/subscribe` and `events/unsubscribe` as the Events extension writes them. The SDK's
client has no names for them: a request is its method, what it takes and what it answers."""

from typing import Any

from mcp import Method, types
from pydantic import ConfigDict


class SubscribeParams(types.RequestParams):
    name: str
    delivery: dict[str, Any]
    arguments: dict[str, Any] | None = None
    cursor: str | None = None


class SubscribeResult(types.Result):
    model_config = ConfigDict(extra="allow")
    result_type: str = "complete"


SUBSCRIBE = Method("events/subscribe", SubscribeParams, SubscribeResult, name_param="name")
