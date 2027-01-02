"""JSON-lines audit log on stdout (shows up in Vercel runtime logs), optionally mirrored to
extra sinks such as the capped Redis activity list shown on the dashboard.

Only identifiers and decisions are logged: never file contents, names, queries or secrets.
"""

import asyncio
import hashlib
import json
import logging
import re
import sys
import threading
from collections import deque
from collections.abc import Callable, Iterable
from contextvars import Context, ContextVar, copy_context
from datetime import UTC, datetime
from typing import Any, Literal

import anyio
import anyio.to_thread
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .observability import stamp

logger = logging.getLogger(__name__)

Decision = Literal["allow", "deny", "error"]
Sink = Callable[[dict[str, Any]], None]

_sinks: list[Sink] = []
_MAX_ID = 200
_MAX_REASON = 300


def set_sinks(sinks: Iterable[Sink]) -> None:
    """Replace the extra sinks (stdout is always written)."""
    _sinks[:] = list(sinks)


def app_tag(grant_id: str) -> str:
    """A short, stable name for one connected app in logs and Activity. A hash, so the
    grant id itself (a store key) is never written out."""
    return hashlib.sha256(f"app\x00{grant_id}".encode()).hexdigest()[:12]


def token_tag(token_name: str) -> str:
    """The same for an API token, which has no connection of its own. Never an app's tag."""
    return "t" + hashlib.sha256(f"token\x00{token_name}".encode()).hexdigest()[:12]


def actor_tag(email: str) -> str:
    """Whose account a server-log line belongs to, without writing the address."""
    return hashlib.sha256(f"actor\x00{email.strip().lower()}".encode()).hexdigest()[:12]


def _actor() -> str | None:
    from .auth import current_actor

    email = current_actor.get()
    return actor_tag(email) if email else None


# Shown on the person's own Activity page, which needs them, but never written to the
# server log: item and role names (the person's own words).
_ACTIVITY_ONLY = ("name", "label")
# An email address anywhere in a logged value (a paired person in `person`, `guest`,
# `owner`, `audience` or a `guest:<email> (App)` token name) becomes its tag.
_EMAIL = re.compile(r"[^\s,;:<>()\[\]\"']+@[^\s,;:<>()\[\]\"']+\.[A-Za-z]{2,}")


def _scrub(value: Any) -> Any:
    if isinstance(value, str) and "@" in value:
        return _EMAIL.sub(lambda m: actor_tag(m.group(0)), value)
    return value


class _Unwritten:
    """Rows recorded on the event loop during one request, for a thread to write: a sink
    is a store call, and one made on the loop holds up every other request."""

    def __init__(self) -> None:
        self._rows: deque[tuple[Context, dict[str, Any]]] = deque()
        self._lock = threading.Lock()

    def __bool__(self) -> bool:
        return bool(self._rows)

    def add(self, record: dict[str, Any]) -> None:
        # With the context it was recorded in, which says whose Activity it belongs to.
        self._rows.append((copy_context(), record))

    def write(self) -> None:
        with self._lock:
            while self._rows:
                context, record = self._rows.popleft()
                context.run(_to_sinks, record)


_unwritten: ContextVar[_Unwritten | None] = ContextVar("unwritten_audit_rows", default=None)


class AuditRowsMiddleware:
    """Writes the rows a request recorded on the event loop before the answer, or the next
    part of it, goes out. Not after it: a serverless instance can be frozen by then."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rows = _Unwritten()

        async def send_after_rows(message: Message) -> None:
            if rows:
                await anyio.to_thread.run_sync(rows.write)
            await send(message)

        token = _unwritten.set(rows)
        try:
            await self.app(scope, receive, send_after_rows)
        finally:
            _unwritten.reset(token)
            if rows:  # it failed, or the caller left, before there was an answer
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(rows.write)


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _to_sinks(record: dict[str, Any]) -> None:
    for sink in list(_sinks):
        try:
            sink(record)
        except Exception:
            logger.warning("audit sink failed", exc_info=True)


def _emit(record: dict[str, Any]) -> None:
    # Only the server log gets the account tag; the Activity sink is already per account.
    line = {k: _scrub(v) for k, v in record.items() if k not in _ACTIVITY_ONLY}
    actor = _actor()
    if actor and "actor" not in line:
        line["actor"] = actor
    stamp(line)  # request_id (and trace_id), so this line can be tied to its request
    sys.stdout.write(json.dumps(line, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    rows = _unwritten.get()
    if rows is not None:
        if _on_event_loop():
            rows.add(record)
            return
        rows.write()  # what the request recorded before this one goes first
    _to_sinks(record)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def audit(
    *,
    tool: str,
    decision: Decision,
    reason: str,
    token_name: str | None,
    role: str | None,
    **ids: str | None,
) -> None:
    record: dict[str, Any] = {
        "ts": _now(),
        "event": "tool_call",
        "token_name": token_name,
        "role": role,
        "tool": tool,
    }
    # Ids come straight from tool arguments. Cap them so a caller cannot write
    # arbitrarily large rows into the log (a guest's calls land on the owner's log).
    record.update({k: v[:_MAX_ID] for k, v in ids.items() if v is not None})
    record["decision"] = decision
    record["reason"] = reason[:_MAX_REASON]
    if decision == "allow" and _changes_something(tool):
        # Kept on Activity whatever else happens (store.records.ActivityLog).
        record["kind"] = "change"
    _emit(record)


def _changes_something(tool: str) -> bool:
    from .policy import changes_something  # policy imports this module

    return changes_something(tool)


# What an unknown caller may put in a log line about itself: printable ASCII, cut short.
_MAX_AGENT = 120
_NOT_PRINTABLE = re.compile(r"[^\x20-\x7e]+")
_COUNTRY = re.compile(r"[A-Z]{2}")


def caller_agent(value: str | None) -> str | None:
    """A User-Agent header as it may be logged and shown: the caller wrote it, so it is
    cut to printable ASCII and a fixed length, and is only ever what the app calls itself."""
    text = " ".join(_NOT_PRINTABLE.sub(" ", value or "").split())
    return text[:_MAX_AGENT] or None


def caller_country(value: str | None) -> str | None:
    """A two-letter country code, or nothing."""
    code = (value or "").strip().upper()
    return code if _COUNTRY.fullmatch(code) else None


def audit_auth_failure(
    reason: str, path: str, *, agent: str | None = None, country: str | None = None
) -> None:
    """A request refused before anyone was identified. `agent` is the caller's own
    User-Agent and `country` where the host says it came from: enough to tell a crawler
    from a person's app afterwards, without keeping an address."""
    # The path is whatever the caller asked for; cap it like a tool argument.
    record: dict[str, Any] = {
        "ts": _now(),
        "event": "auth",
        "path": str(path)[:_MAX_ID],
    }
    seen = {"agent": caller_agent(agent), "country": caller_country(country)}
    record.update({k: v for k, v in seen.items() if v})
    record["decision"] = "deny"
    record["reason"] = str(reason)[:_MAX_REASON]
    _emit(record)


def audit_owner(action: str, decision: Decision = "allow", **fields: str | None) -> None:
    """Dashboard actions: sign-in, grant, revoke, request decisions."""
    record: dict[str, Any] = {"ts": _now(), "event": "owner", "action": action}
    # Some fields carry form input (ids, addresses, names); cap each text one.
    record.update(
        {k: v[:_MAX_ID] if isinstance(v, str) else v for k, v in fields.items() if v is not None}
    )
    record["decision"] = decision
    _emit(record)
