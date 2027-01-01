"""What `/mcp` puts on the wire, written down: the same messages, sent over HTTP to the real
app on made-up data, with everything that differs from run to run replaced.

It exists for changes underneath the server (a new MCP SDK, a new transport). Nothing here
imports the SDK, so the same file runs on the code before and after:

    uv run python -m tests.wire_record before.json     # on the old code
    uv run python -m tests.wire_record after.json      # on the new code, then diff the two

tests/test_wire.py holds a short part of it to what tests/fixtures/mcp_wire.json says. That
file was written by the server on mcp 1.30, with:

    python -m tests.wire_record --short tests/fixtures/mcp_wire.json
"""

import base64
import collections
import json
import random
import re
import secrets
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from botrbac_server.store import MemoryStore
from tests import everything
from tests.conftest import OWNER_EMAIL, TOKENS
from tests.dash import MCP_HEADERS, client, post
from tests.test_mcp_oauth import DONE, connect

OLD_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

_CHANGES = (
    (re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(\+00:00|Z)?"), "<time>"),
    (re.compile(r"\d{4}-\d\d-\d\d(?!-)"), "<day>"),
    (re.compile(r"\b[0-9a-f]{12,}\b"), "<id>"),
    (re.compile(r"\b[0-9a-f]{8}\b"), "<tag>"),
    (re.compile(r"\blnk_[\w-]{16,}"), "<secret>"),  # one in twelve has no digit in it
    (re.compile(r"(?=[\w-]*[A-Z])(?=[\w-]*[a-z])(?=[\w-]*\d)[\w-]{16,}"), "<secret>"),
    # A made id or token (16 or 32 bytes) that happens to have no digit in it.
    (
        re.compile(r"(?<![\w-])(?=[\w-]*[A-Z])(?=[\w-]*[a-z])(?:[\w-]{43}|[\w-]{22})(?![\w-])"),
        "<secret>",
    ),
    (re.compile(r"\b[a-z]+_(?=[\w-]*\d)[\w-]{20,}\b"), "<ref>"),
    (re.compile(r"\"(epoch|expires_at|ts|seen_seconds_ago)\": ?[\d.]+"), r'"\1": 0'),
)
# Protocol revisions are dates too, and are what this is about.
_VERSION = re.compile(r"(2024-11-05|2025-03-26|2025-06-18|2025-11-25|2026-07-28|1999-01-01)(?!T)")


def steady(text: str) -> str:
    """`text` without what is made up anew in each run: times, ids, secrets."""
    text = _VERSION.sub(lambda m: "version~" + m[1].replace("-", "~"), text)
    for pattern, instead in _CHANGES:
        text = pattern.sub(instead, text)
    return re.sub(r"version~(\d+)~(\d\d)~(\d\d)", lambda m: "-".join(m.groups()), text)


def _kept(value: Any) -> Any:
    """`value` with every string steadied, JSON inside a text too."""
    if isinstance(value, dict):
        return {key: 0 if key == "seen_seconds_ago" else _kept(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_kept(item) for item in value]
    return steady(value) if isinstance(value, str) else value


class Wire:
    """Sends requests to one app and says what came back."""

    def __init__(self, app: Any, world: Any = None) -> None:
        self.world = world
        self.http = client(app)

    def send(
        self,
        body: Any,
        token: str | None,
        path: str = "/mcp",
        method: str = "POST",
        headers: dict[str, str | None] | None = None,
    ) -> dict[str, Any]:
        """The status, the headers that matter and the body. `headers` are added to the usual
        ones, or with None taken away. A `body` that is bytes, or an iterator, goes as it is."""
        sent = dict(MCP_HEADERS)
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        for name, value in (headers or {}).items():
            sent.pop(name, None)
            if value is not None:
                sent[name] = value
        raw = body if isinstance(body, bytes | Iterator) else json.dumps(body).encode()
        r = self.http.request(method, path, content=raw, headers=sent)
        kept = {
            name: steady(r.headers[name])
            for name in ("content-type", "allow", "www-authenticate", "mcp-session-id")
            if name in r.headers
        }
        try:
            said: Any = _kept(r.json())
        except ValueError:
            said = steady(r.text)
        return {"status": r.status_code, "headers": kept, "body": said}

    def rpc(self, method: str, params: Any, token: str | None, **how: Any) -> dict[str, Any]:
        body = {"jsonrpc": "2.0", "id": 7, "method": method}
        return self.send(body | ({} if params is None else {"params": params}), token, **how)

    def call(self, tool: str, arguments: Any, token: str, **how: Any) -> dict[str, Any]:
        return self.rpc("tools/call", {"name": tool, "arguments": arguments}, token, **how)


def opening(version: str) -> dict[str, Any]:
    return {
        "protocolVersion": version,
        "capabilities": {},
        "clientInfo": {"name": "wire", "version": "0"},
    }


def prepared(**settings: Any) -> tuple[Wire, dict[str, tuple[str, str]]]:
    """A world that uses everything, and its callers: name -> (token, path)."""
    world = everything.build(MemoryStore(), **settings)
    post(world.owner, "/roles/save", new="1", name="Loose only", level="editor", item=["loose-doc"])
    plain = connect(world.owner, DONE, name="Plain", role="viewer")[1]["access_token"]
    return Wire(world.app, world), {
        "token viewer": (TOKENS["viewer"], "/mcp"),
        "token editor": (TOKENS["editor"], "/mcp"),
        "token admin": (TOKENS["admin"], "/mcp"),
        "app with everything": (world.token, "/mcp"),
        "app as connected": (plain, "/mcp"),
        "another person's app": (world.eve_token, "/mcp"),
        "named role": (TOKENS["admin"], "/mcp/role/loose-only"),
        "no such role": (TOKENS["admin"], "/mcp/role/nothing"),
    }


def frame(wire: Wire, token: str) -> dict[str, Any]:
    """How the server answers whatever the tool: opening, errors, refusals and HTTP."""
    out: dict[str, Any] = {}
    for version in (*OLD_VERSIONS, "1999-01-01"):
        out[f"initialize {version}"] = wire.rpc("initialize", opening(version), token)
    for name, params in {
        "ping": None,
        "prompts/list": None,
        "resources/list": None,
        "resources/templates/list": None,
        "resources/read": {"uri": "file:///x"},
        "prompts/get": {"name": "nothing"},
        "logging/setLevel": {"level": "debug"},
        "completion/complete": {
            "ref": {"type": "ref/prompt", "name": "x"},
            "argument": {"name": "a", "value": "b"},
        },
        "no/such/method": {},
        "initialize": {"protocolVersion": 5},
        "tools/call": {"arguments": {}},
    }.items():
        out[f"rpc {name}"] = wire.rpc(name, params, token)

    out["the watch_mailbox prompt"] = wire.rpc("prompts/get", {"name": "watch_mailbox"}, token)
    ids = wire.world.ids
    for name, tool, arguments in (
        ("allowed", "get_metadata", {"file_id": "proj-notes"}),
        ("not allowed", "read_file", {"file_id": "priv-secret"}),
        ("bad file id", "read_file", {"file_id": "bad id"}),
        ("missing argument", "read_file", {}),
        ("wrong type", "read_file", {"file_id": ["a"]}),
        ("unknown argument", "read_file", {"file_id": "proj-notes", "colour": "red"}),
        ("argument of another tool", "read_file", {"file_id": "proj-notes", "query": "x"}),
        ("unknown tool", "no_such_tool", {}),
        ("no arguments", "list_links", None),
        ("arguments that are a list", "read_file", ["proj-notes"]),
        ("half a surrogate pair", "read_file", {"file_id": "\ud800"}),
        ("another service", "read_file", {"file_id": ids["file_id"], "service": "onedrive"}),
        ("a service it lacks", "trash_file", {"file_id": "x", "service": "onedrive"}),
        ("an empty search", "search_files", {"query": "nothing like it"}),
    ):
        out[f"call {name}"] = wire.call(tool, arguments, token)
    viewer = TOKENS["viewer"]
    out["call above the level"] = wire.call("trash_file", {"file_id": "loose-doc"}, viewer)
    wire.world.fail("drive", RuntimeError("the text of an exception"))
    out["call that breaks"] = wire.call("search_files", {"query": "x"}, token)
    wire.world.fail("drive", None)

    ask = {"jsonrpc": "2.0", "id": 7, "method": "ping"}
    out["notification"] = wire.send(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}, token
    )
    out["cancelled"] = wire.send(
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}}, token
    )
    out["text id"] = wire.send({**ask, "id": "seven"}, token)
    out["no id, no method"] = wire.send({"jsonrpc": "2.0"}, token)
    out["a batch"] = wire.send([ask], token)
    out["not JSON"] = wire.send(b"{", token)
    out["not JSON-RPC"] = wire.send({"id": 7, "method": "ping"}, token)
    out["an answer"] = wire.send({"jsonrpc": "2.0", "id": 7, "result": {}}, token)
    for method in ("GET", "DELETE", "PUT", "OPTIONS"):
        out[f"HTTP {method}"] = wire.send(b"", token, method=method)
    out["no bearer"] = wire.send(ask, None)
    out["an app at another address"] = wire.send(ask, token, path="/mcp/role/loose-only")
    out["wrong bearer"] = wire.send(ask, "x" * 43)
    for name, headers in {
        "accept JSON only": {"Accept": "application/json"},
        "accept events only": {"Accept": "text/event-stream"},
        "accept anything": {"Accept": "*/*"},
        "accept a page": {"Accept": "text/html"},
        "no accept": {"Accept": ""},
        "plain text body": {"Content-Type": "text/plain"},
        "another host": {"Host": "elsewhere.example.org"},
        "another origin": {"Origin": "https://elsewhere.example.org"},
        "a session id": {"Mcp-Session-Id": "made-up"},
        "an unknown version": {"MCP-Protocol-Version": "1999-01-01"},
    }.items():
        out[name] = wire.send(ask, token, headers=headers)
    for version in OLD_VERSIONS:
        out[f"call on {version}"] = wire.call(
            "get_metadata",
            {"file_id": "proj-notes"},
            token,
            headers={"MCP-Protocol-Version": version},
        )
    # The test settings read bodies up to 6 * 4096 bytes and one megabyte (body_limit_for).
    big = json.dumps({**ask, "params": {"x": "a" * 1_100_000}}).encode()
    out["too large, declared"] = wire.send(big, token)
    out["too large, not declared"] = wire.send(iter([big[:600_000], big[600_000:]]), token)
    return out


def metadata(wire: Wire) -> dict[str, Any]:
    return {
        path: wire.send(b"", None, path=path, method="GET")
        for path in (
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
            "/.well-known/ai-catalog.json",
            "/mcp/server-card",
        )
    }


def everything_said(note: Callable[[str], None] = lambda _said: None) -> dict[str, Any]:
    """`frame`, each caller's instructions and tools, and every tool called by each caller."""
    wire, callers = prepared()
    out: dict[str, Any] = {"metadata": metadata(wire), "frame": frame(wire, wire.world.token)}
    registered = wire.world.app.state.mcp._tool_manager.list_tools()
    for name, (token, path) in callers.items():
        note(name)
        said = out[name] = {
            "initialize": wire.rpc("initialize", opening("2025-06-18"), token, path=path),
            "tools/list": wire.rpc("tools/list", None, token, path=path),
        }
        for tool in registered:
            given = wire.world.arguments({"name": tool.name, "inputSchema": tool.parameters})
            how = {"path": path}
            said[f"{tool.name} {{}}"] = wire.call(tool.name, {}, token, **how)
            said[f"{tool.name} wrong"] = wire.call(
                tool.name, dict.fromkeys(given, {}), token, **how
            )
            said[tool.name] = wire.call(tool.name, given, token, **how)
    return out


def short(said: Any) -> Any:
    """`frame` without what other tests hold and what changes for other reasons: our version,
    the instructions, a prompt's words, and a tool's answer said again as text."""
    if isinstance(said, list):
        return [short(item) for item in said]
    if not isinstance(said, dict):
        return said
    out = {key: short(value) for key, value in said.items()}
    if "instructions" in out:
        out["instructions"] = "<instructions>"
    if "serverInfo" in out:
        out["serverInfo"]["version"] = "<version>"
    if "messages" in out:
        out["messages"][0]["content"]["text"] = "<prompt>"
    if not isinstance(out.get("content"), list) or not out["content"]:
        return out
    first = out["content"][0]
    try:
        again = json.loads(first.get("text", ""))
    except ValueError:
        return out
    structured = said.get("structuredContent") or {}
    # The notice of unread mail is in the structured answer, and in the text on its own.
    if again == {key: value for key, value in structured.items() if key != "unread_mail"}:
        first["text"] = "<structuredContent, as JSON>"
    return out


def _same_every_run() -> None:
    """Make up the same ids in each run, so that lists sorted by them keep their order. Each
    place in the code has numbers of its own: what an SDK draws moves nobody else's."""
    drawn: collections.Counter[str] = collections.Counter()

    def seeded(size: int | None = None) -> bytes:
        frame = sys._getframe(1)
        while frame.f_code.co_filename.endswith(("secrets.py", "uuid.py", "wire_record.py")):
            assert frame.f_back is not None
            frame = frame.f_back
        at = f"{Path(frame.f_code.co_filename).name}:{frame.f_code.co_name}"
        drawn[at] += 1
        return random.Random(f"{at}:{drawn[at]}").randbytes(size or 32)  # noqa: S311

    secrets.token_bytes = seeded
    secrets.token_hex = lambda size=None: seeded(size).hex()
    secrets.token_urlsafe = lambda size=None: (
        base64.urlsafe_b64encode(seeded(size)).rstrip(b"=").decode()
    )
    secrets.choice = lambda options: options[int.from_bytes(seeded(8)) % len(options)]
    uuid.uuid4 = lambda: uuid.UUID(bytes=seeded(16), version=4)


if __name__ == "__main__":
    _same_every_run()
    assert OWNER_EMAIL.endswith("@example.com")
    *how, where = sys.argv[1:]
    if how == ["--short"]:
        wire, _ = prepared()
        written = short(frame(wire, wire.world.token))
    else:
        written = everything_said(lambda said: print(said, file=sys.stderr))
    text = json.dumps(written, indent=1, ensure_ascii=False)
    Path(where).write_text(text + "\n", encoding="utf-8")
