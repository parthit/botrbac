"""Sender names: the arguments an agent types its own name in, filled in by the gateway.

Some servers let every client say who it is (`"from": "alice"`). `sender_fields` in such a
server's entry in config.json lists those arguments. The gateway writes this agent's and
this computer's name over them, on tools and on event subscriptions, so an agent can act
only as itself. The computer's name comes from the website's policy, not from the agent.

For each field: filled in when the server requires it, written over when the agent gave it,
and left out otherwise. Only arguments at the top level are covered.
"""

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

from . import policy

MAX_FIELDS = 20
_FIELD = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")


class SenderError(ValueError):
    """A call that cannot be sent under the agent's own name; the message is for the agent."""


def problem(fields: Any) -> str:
    """Why a `sender_fields` value cannot be used, or ""."""
    if (
        isinstance(fields, list)
        and 0 < len(fields) <= MAX_FIELDS
        and all(isinstance(f, str) and _FIELD.fullmatch(f) for f in fields)
    ):
        return ""
    return "not a list of argument names"


def _part(text: str, limit: int) -> str:
    return _UNSAFE.sub("-", text).strip("-.")[:limit]


def name(agent: str | None) -> str:
    """`<agent>/<computer>-<short id>`. Two computers never share one, whatever they are
    called. Raises SenderError when the website has not said which computer this is."""
    cached = policy.load_cached() or {}
    terminal = _mapping(_mapping(cached.get("policy")).get("terminal"))
    terminal_id = str(terminal.get("id") or "")
    if not terminal_id:
        raise SenderError(
            "this computer's name is not known yet, so this call has no sender. Ask your "
            "person to run: botrbac sync"
        )
    short = hashlib.sha256(terminal_id.encode()).hexdigest()[:6]
    computer = _part(str(terminal.get("name") or ""), 40) or "computer"
    return f"{_part(agent or '', 40) or 'mcp-client'}/{computer}-{short}"


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _properties(schema: Any) -> dict[str, Any]:
    found = schema.get("properties") if isinstance(schema, Mapping) else None
    return found if isinstance(found, dict) else {}


def _required(schema: Any) -> list[Any]:
    found = schema.get("required") if isinstance(schema, Mapping) else None
    return found if isinstance(found, list) else []


def _bare(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def shown(schema: dict[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    """A server's input schema as the agent sees it: the sender fields say that Bot RBAC
    fills them in, and are not asked for."""
    mine = set(fields)
    properties = _properties(schema)
    if not mine & properties.keys():
        return schema
    note = "Filled in by Bot RBAC with your own name, whatever you send."
    out = {
        **schema,
        "properties": {
            key: {**value, "description": note}
            if key in mine and isinstance(value, dict)
            else value
            for key, value in properties.items()
        },
    }
    if "required" in schema:
        out["required"] = [key for key in _required(schema) if key not in mine]
    return out


def pin(
    schema: Any, arguments: Mapping[str, Any], fields: Iterable[str], agent: str | None
) -> dict[str, Any]:
    """The arguments to send, with the agent's own name in every sender field."""
    mine = list(fields)
    out = dict(arguments)
    if not mine:
        return out
    properties, required = _properties(schema), _required(schema)
    bare = {_bare(f) for f in mine}
    for key in out:
        # `From` or `from_`: a server may read it as the field it looks like.
        if key not in mine and key not in properties and _bare(key) in bare:
            raise SenderError(f"{key!r} is not an argument here. Leave it out")
    everything = out.get("all")
    if everything not in (None, False) and any(f in properties or f in out for f in mine):
        raise SenderError("all is not allowed here: it would include what is for others")
    for key in mine:
        if key in out or key in required:
            out[key] = name(agent)
    return out
