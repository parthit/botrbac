"""Half of a surrogate pair (JSON `"\\ud83d"` with no second half) in a request to `/mcp`.

The MCP SDK's JSON parser refuses such a body as a whole: HTTP 400 "Parse error", which
many clients take for a broken connection. An assistant that cut an emoji in two should
read what to change instead. So the half is replaced before the SDK reads the body, and
the call is marked: `policy.require` refuses a marked call as `invalid_input`, after the
role check and with an Activity row. The replaced text never reaches a tool.
"""

import json
import re
from contextvars import ContextVar
from typing import Any

from starlette.types import Message, Receive

_SURROGATE = re.compile("[\ud800-\udfff]")

# True while a tool call whose arguments held half a character is being answered.
arguments_were_cut: ContextVar[bool] = ContextVar("arguments_were_cut", default=False)


def has_half(text: str) -> bool:
    return _SURROGATE.search(text) is not None


async def replace_halves(receive: Receive) -> Receive:
    """Reads the body and returns a `receive` that gives it again. Only a body with half a
    character in it is changed. A client that went away is passed on as that."""
    chunks: list[bytes] = []
    more = True
    while more:
        message = await receive()
        if message["type"] != "http.request":
            return _again(message, receive)
        chunks.append(message.get("body") or b"")
        more = bool(message.get("more_body"))
    body = _repaired(b"".join(chunks))
    return _again({"type": "http.request", "body": body, "more_body": False}, receive)


def _again(first: Message, receive: Receive) -> Receive:
    waiting = [first]

    async def replay() -> Message:
        return waiting.pop() if waiting else await receive()

    return replay


def _repaired(body: bytes) -> bytes:
    if b"\\ud" not in body and b"\\uD" not in body:
        return body
    try:
        message = json.loads(body)
        whole = _without_halves(message)
    except (ValueError, RecursionError):
        return body  # not JSON: the SDK says so
    if whole == message:
        return body
    params, ours = (m.get("params") if isinstance(m, dict) else None for m in (message, whole))
    if (
        isinstance(params, dict)
        and isinstance(ours, dict)
        and params.get("arguments") != ours.get("arguments")
    ):
        arguments_were_cut.set(True)
    return json.dumps(whole, ensure_ascii=False, separators=(",", ":")).encode()


def _without_halves(value: Any) -> Any:
    if isinstance(value, str):
        return _SURROGATE.sub("\ufffd", value)
    if isinstance(value, dict):
        return {_without_halves(k): _without_halves(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_halves(v) for v in value]
    return value
