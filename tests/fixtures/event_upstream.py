"""An MCP server with the Events extension, over stdio and written without the SDK, so that a
test can make it send anything. The test drives it through its tools:

- `say {"lines": [[kind, params], ...]}` sends `notifications/events/<kind>`. They go to the
  newest stream unless params hold their own `_meta`.
- `answer {"result": {...}}` or `{"error": {...}}` is what the next `events/poll` gets.
- `finish` ends the newest stream; `state` says what was asked, streamed and cancelled.

The first argument `old` makes it know only `initialize`, `none` leaves the extension out,
and `talks` sends one event on every stream and in the first poll."""

import json
import sys
from typing import Any

MODE = sys.argv[1] if len(sys.argv) > 1 else "new"
SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"
CAPABILITIES: dict[str, Any] = {"tools": {}}
if MODE != "none":
    CAPABILITIES["extensions"] = {"io.modelcontextprotocol/events": {"listChanged": False}}
INFO = {"name": "events", "version": "1"}
OPEN = {"type": "object", "properties": {"topic": {"type": "string"}}}
SENDER = {
    "type": "object",
    "properties": {
        "agent": {"type": "string", "description": "Your own name."},
        "all": {"type": "boolean"},
    },
    "required": ["agent"],
}
EVENTS = [
    {"name": "news", "description": "News.", "delivery": ["poll", "push", "webhook"]},
    {"name": "alerts", "description": "Alerts.", "delivery": ["poll", "push"]},
    {"name": "odd name", "description": "Odd.", "delivery": ["push"]},
    {"name": "odd_name", "description": "The same again.", "delivery": ["push"]},
    {"name": "hooks", "description": "Webhook only.", "delivery": ["webhook"]},
    {"name": "polled", "description": "Poll only.", "delivery": ["poll"]},
    {"name": "mine", "description": "Yours.", "delivery": ["poll", "push"], "inputSchema": SENDER},
]
state: dict[str, Any] = {"streams": [], "cancelled": [], "asked": [], "called": []}
answers: list[dict[str, Any]] = []
ONE = {
    "eventId": "e1",
    "timestamp": "2026-12-31T00:00:00Z",
    "data": {"text": "caf\u00e9 \x1b[31m"},
}
if MODE == "talks":
    answers.append({"result": {"events": [{**ONE, "name": "polled"}], "cursor": "p1"}})


def write(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    sys.stdout.flush()


def say(kind: str, params: dict[str, Any]) -> None:
    streams = state["streams"]
    meta = {SUBSCRIPTION: streams[-1]} if streams else {}
    write({"method": f"notifications/events/{kind}", "params": {"_meta": meta, **params}})


def tool(name: str, arguments: dict[str, Any]) -> Any:
    if name == "say":
        for kind, params in arguments["lines"]:
            say(kind, params)
    elif name == "answer":
        answers.append(arguments)
    elif name == "finish":
        write({"id": state["streams"][-1], "result": {"resultType": "complete"}})
    elif name == "post":
        state["called"].append(arguments)
    return state


def handle(message: dict[str, Any]) -> None:
    method, params = message.get("method"), message.get("params") or {}
    if method == "notifications/cancelled":
        state["cancelled"].append(params.get("requestId"))
    if "id" not in message:
        return

    def ok(result: dict[str, Any]) -> None:
        write({"id": message["id"], "result": {"resultType": "complete", **result}})

    if method == "server/discover" and MODE != "old":
        ok(
            {
                "supportedVersions": ["2026-07-28"],
                "capabilities": CAPABILITIES,
                "serverInfo": INFO,
                "ttlMs": 0,
                "cacheScope": "private",
            }
        )
    elif method == "initialize":
        version = params["protocolVersion"]
        ok({"protocolVersion": version, "capabilities": CAPABILITIES, "serverInfo": INFO})
    elif method == "tools/list":
        tools = [
            {"name": name, "description": name, "inputSchema": schema}
            for name, schema in [
                *((n, {"type": "object"}) for n in ("say", "answer", "finish", "state")),
                ("read_all", {"type": "object"}),
                (
                    "post",
                    {
                        "type": "object",
                        "properties": {
                            "from": {"type": "string"},
                            "unread_by": {"type": "string"},
                            "text": {"type": "string"},
                        },
                        "required": ["from", "text"],
                    },
                ),
            ]
        ]
        ok({"tools": tools, "ttlMs": 0, "cacheScope": "private"})
    elif method == "tools/call":
        said = json.dumps(tool(params["name"], params.get("arguments") or {}))
        ok({"content": [{"type": "text", "text": said}]})
    elif method == "events/list" and MODE != "none":
        ok(
            {
                "events": [
                    {"inputSchema": OPEN, "payloadSchema": {"type": "object"}, **e} for e in EVENTS
                ]
            }
        )
    elif method == "events/poll":
        state["asked"].append(params)
        prepared = answers.pop(0) if answers else {"result": {"events": [], "cursor": "p1"}}
        if "error" in prepared:
            write({"id": message["id"], "error": prepared["error"]})
        else:
            ok({"truncated": False, "hasMore": False, "nextPollMs": 5, **prepared["result"]})
    elif method == "events/stream":
        state["asked"].append(params)
        state["streams"].append(message["id"])
        if (params.get("arguments") or {}).get("topic") != "silent":
            say("active", {"cursor": "s0", "truncated": False, "heartbeatMs": 1})
        if MODE == "talks":
            say("event", {**ONE, "name": params["name"], "cursor": "s1"})
    else:
        write({"id": message["id"], "error": {"code": -32601, "message": "Method not found"}})


for line in sys.stdin:
    handle(json.loads(line))
