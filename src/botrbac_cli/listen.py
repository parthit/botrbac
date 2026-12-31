"""`botrbac listen`: print the events this computer's role lets through, one JSON line each.

It is the gateway's own code (events.py) with a terminal in place of an agent: the same
servers from config.json, the same role, checked again for each event, the same rows in
Activity. Lines go to stdout; everything else is said on stderr.
"""

import asyncio
import json
import random
import sys
from typing import Any

from mcp import MCPError

from . import policy
from .events import INTERNAL_ERROR, EventType, PollParams, StreamParams
from .gateway import Gateway, running, servers_to_run
from .patterns import normalize_server
from .queue import AuditQueue

AGENT = "listen"
LONGEST_PAUSE = 60.0


class ListenError(Exception):
    """Nothing to listen to; the message is for the person."""


def _say(text: str) -> None:
    print(f"botrbac: {text}", file=sys.stderr)


def _asks_for(etype: EventType, filled: tuple[str, ...], given: dict[str, Any]) -> list[str]:
    """The arguments the event cannot do without that nobody has given."""
    needed = etype.input_schema.get("required")
    listed = needed if isinstance(needed, list) else []
    return [str(key) for key in listed if key not in filled and key not in given]


def choose(gateway: Gateway, wanted: list[str], arguments: dict[str, Any]) -> list[str]:
    """The events to listen to: those named, or all the role allows. One is named as the
    server calls it, as the gateway does (`server__event`) or as a role does."""
    offered = gateway.events.routes
    if not offered:
        raise ListenError("none of these servers offers events.")
    if wanted:
        chosen = []
        for name in wanted:
            found = [x for x, (_up, etype) in offered.items() if name in (x, etype.name, etype.id)]
            if not found:
                raise ListenError(f"no event called {name}. There are: {', '.join(offered)}")
            chosen += [x for x in found if x not in chosen]
        return chosen
    allowed = [x for x, (_up, e) in offered.items() if gateway.enforcer.decide(e.id).allowed]
    if not allowed:
        first = next(iter(offered.values()))[1].id
        raise ListenError(policy.blocked_text(first, gateway.enforcer.decide(first)))
    ready = []
    for exposed in allowed:
        upstream, etype = offered[exposed]
        missing = _asks_for(etype, upstream.sender_fields, arguments)
        if missing:
            _say(f"{exposed} needs {', '.join(missing)}: use --event {exposed} --arguments JSON")
        else:
            ready.append(exposed)
    if not ready:
        raise ListenError("no event left to listen to.")
    return ready


async def follow(gateway: Gateway, exposed: str, arguments: dict[str, Any]) -> None:
    """Print one event's occurrences until the subscription is refused or ended. A server
    that fails is asked again, a little later each time, from the last event printed."""
    _upstream, etype = gateway.events.routes[exposed]
    cursor: str | None = None
    ended = ""
    pause = 1.0

    async def send(kind: str, params: dict[str, Any]) -> None:
        nonlocal cursor, ended, pause
        if kind == "event":
            _print(params)
        if params.get("truncated"):
            _say(f"{exposed}: some events were missed")
        if kind == "active":
            pause = 1.0
        if kind == "terminated":
            ended = str(params["error"]["message"])
        elif kind == "error":
            _say(f"{exposed}: {params['error']['message']}")
        else:
            cursor = params.get("cursor") or cursor

    while not ended:
        try:
            if "push" in etype.delivery:
                await gateway.events.stream(
                    StreamParams(name=exposed, arguments=arguments, cursor=cursor), send
                )
            else:
                got = await gateway.events.poll(
                    PollParams(name=exposed, arguments=arguments, cursor=cursor)
                )
                for event in got.events:
                    _print(event)
                if got.truncated:
                    _say(f"{exposed}: some events were missed")
                cursor, pause = got.cursor, 1.0
                await asyncio.sleep(0 if got.has_more else (got.next_poll_ms or 0) / 1000)
                continue
        except MCPError as exc:
            if exc.error.code != INTERNAL_ERROR:
                _say(f"{exposed}: {exc.error.message}")
                return
            _say(f"{exposed}: {exc.error.message}; trying again")
        if not ended:
            await asyncio.sleep(pause * random.uniform(0.5, 1))  # noqa: S311 - only spreads load
            pause = min(pause * 2, LONGEST_PAUSE)
    _say(f"{exposed} ended: {ended}")


def _print(event: dict[str, Any]) -> None:
    """ASCII only, so what an event says cannot move the cursor or colour the screen."""
    line = {key: event[key] for key in ("name", "eventId", "timestamp", "data")}
    print(json.dumps(line, separators=(",", ":")), flush=True)


async def listen(
    servers: list[str], wanted: list[str], arguments: dict[str, Any], agent: str | None, api: Any
) -> None:
    """Runs until every subscription has ended. Raises ListenError when none can start."""
    known = {normalize_server(str(name)): spec for name, spec in servers_to_run().items()}
    names = [normalize_server(name) for name in servers]
    for name in names:
        if name not in known:
            raise ListenError(f"no server called {name} here (botrbac servers list).")
    use = {name: spec for name, spec in known.items() if not names or name in names}
    if not use:
        raise ListenError("no MCP servers yet. Add one: botrbac servers add NAME (see --help).")
    gateway = Gateway(policy.Enforcer(), AuditQueue(), agent or AGENT, api, events_only=True)
    async with running(gateway, use):
        chosen = choose(gateway, wanted, arguments)
        _say(f"listening to {', '.join(chosen)}. Ctrl-C ends it.")
        await asyncio.gather(*(follow(gateway, exposed, arguments) for exposed in chosen))
