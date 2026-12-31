"""`/mcp` for a client on the 2026-07-28 protocol, next to one on an older one.

The new protocol has no `initialize`: every request names its version, the client and what it
can do, and `server/discover` answers what `initialize` did. Who may do what is the same."""

import json
from typing import Any

import pytest
from mcp.server.extension import Extension, MethodBinding, ToolBinding
from mcp.types import METHOD_NOT_FOUND, RequestParams
from mcp.types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS

from botrbac_server.auth import Principal, current_principal
from botrbac_server.config import Role
from botrbac_server.server import (
    StatelessMCPEndpoint,
    UnguardedToolError,
    build_app,
    create_mcp,
)
from botrbac_server.tool_listing import ToolListing
from tests.conftest import TOKENS, make_settings
from tests.dash import client, login, post
from tests.test_mcp_oauth import connect
from tests.wire_record import OLD_VERSIONS, Wire, opening, prepared

NEW = "2026-07-28"
_KEY = "io.modelcontextprotocol/"


def modern(wire: Wire, method: str, params: Any, token: str | None, **how: Any) -> dict[str, Any]:
    """One request as a client on the new protocol sends it."""
    about = {
        f"{_KEY}protocolVersion": NEW,
        f"{_KEY}clientCapabilities": {},
        f"{_KEY}clientInfo": {"name": "wire", "version": "0"},
    }
    headers = {"MCP-Protocol-Version": NEW, "Mcp-Method": method}
    if "name" in (params or {}):
        headers["Mcp-Name"] = params["name"]
    headers |= how.pop("headers", {})
    return wire.rpc(method, {**(params or {}), "_meta": about}, token, headers=headers, **how)


def result(answer: dict[str, Any]) -> dict[str, Any]:
    """A result without what only the new protocol adds around it."""
    assert answer["status"] == 200, answer
    kept = dict(answer["body"]["result"])
    for key in ("resultType", "ttlMs", "cacheScope", "_meta"):
        kept.pop(key, None)
    return kept


@pytest.fixture(scope="module")
def busy() -> tuple[Wire, dict[str, tuple[str, str]]]:
    return prepared()


CALLERS = (
    "token viewer",
    "token editor",
    "token admin",
    "app with everything",
    "app as connected",
    "another person's app",
    "named role",
)


def test_the_sdk_speaks_the_versions_we_say() -> None:
    assert (*HANDSHAKE_PROTOCOL_VERSIONS,) == OLD_VERSIONS
    assert (*MODERN_PROTOCOL_VERSIONS,) == (NEW,)


@pytest.mark.parametrize("caller", CALLERS)
def test_both_protocols_tell_a_caller_the_same(busy, caller) -> None:
    wire, callers = busy
    token, path = callers[caller]
    old = wire.rpc("initialize", opening("2025-11-25"), token, path=path)["body"]["result"]
    new = modern(wire, "server/discover", None, token, path=path)["body"]["result"]
    assert NEW in new["supportedVersions"]
    assert new["instructions"] == old["instructions"]
    assert new["_meta"][f"{_KEY}serverInfo"] == old["serverInfo"]
    offered = {"tools", "prompts", "resources", "extensions"}
    assert set(new["capabilities"]) == set(old["capabilities"]) == offered
    assert new["capabilities"]["extensions"] == old["capabilities"]["extensions"]
    listed = modern(wire, "tools/list", None, token, path=path)
    assert result(listed) == result(wire.rpc("tools/list", None, token, path=path))
    # Each caller has a list of its own: nobody may keep it for another.
    assert listed["body"]["result"]["cacheScope"] == "private"
    assert listed["body"]["result"]["ttlMs"] == 0


def test_callers_are_told_different_things(busy) -> None:
    wire, callers = busy
    said, lists = set(), set()
    for caller in CALLERS:
        token, path = callers[caller]
        said.add(
            modern(wire, "server/discover", None, token, path=path)["body"]["result"][
                "instructions"
            ]
        )
        lists.add(json.dumps(result(modern(wire, "tools/list", None, token, path=path))))
    assert len(said) > 3 and len(lists) == len(CALLERS)


CALLS: tuple[tuple[str, str, Any], ...] = (
    ("token viewer", "read_file", {"file_id": "loose-doc"}),
    ("token viewer", "trash_file", {"file_id": "loose-doc"}),
    ("token editor", "read_file", {"file_id": "priv-secret"}),
    ("token editor", "read_file", {"file_id": "bad id"}),
    ("token editor", "read_file", {}),
    ("token editor", "read_file", {"file_id": "loose-doc", "colour": "red"}),
    ("token editor", "read_file", {"file_id": "\ud800"}),
    ("token editor", "no_such_tool", {}),
    ("named role", "read_file", {"file_id": "loose-doc"}),
    ("named role", "read_file", {"file_id": "proj-notes"}),
    ("app with everything", "read_file", {"file_id": "x", "service": "onedrive"}),
    # Has unread mail: the answer says so.
    ("app with everything", "get_metadata", {"file_id": "proj-notes"}),
    ("another person's app", "get_metadata", {"file_id": "proj-notes"}),
)


@pytest.mark.parametrize(("caller", "tool", "arguments"), CALLS)
def test_a_call_is_answered_the_same(busy, caller, tool, arguments) -> None:
    wire, callers = busy
    token, path = callers[caller]
    old = result(wire.call(tool, arguments, token, path=path))
    new = result(
        modern(wire, "tools/call", {"name": tool, "arguments": arguments}, token, path=path)
    )
    if old["isError"]:  # an access request has an id of its own each time it is new
        assert new["structuredContent"]["error"] == old["structuredContent"]["error"]
    assert new == old


def test_the_calls_above_are_the_cases_they_are_meant_to_be(busy) -> None:
    wire, callers = busy
    codes = []
    for caller, tool, arguments in CALLS:
        token, path = callers[caller]
        said = result(
            modern(wire, "tools/call", {"name": tool, "arguments": arguments}, token, path=path)
        )
        codes.append(said["structuredContent"].get("error"))
        if codes[-1] is None and caller == "app with everything":
            assert said["structuredContent"]["unread_mail"]["count"] == 1
    assert codes == [
        None,
        "permission_denied",
        "access_required",
        "invalid_input",
        "invalid_input",
        "invalid_input",
        "invalid_input",
        "unknown_tool",
        None,
        "role_scope",
        "access_required",
        None,
        "shared_with_you",
    ]


def test_a_broken_tool_says_no_more_than_before(busy) -> None:
    wire, callers = busy
    token, path = callers["app with everything"]
    call = {"name": "search_files", "arguments": {"query": "x"}}
    wire.world.fail("drive", RuntimeError("the text of an exception"))
    try:
        said = modern(wire, "tools/call", call, token, path=path)
    finally:
        wire.world.fail("drive", None)
    assert result(said)["isError"] and "the text of an exception" not in json.dumps(said)


def test_what_is_refused_before_a_tool(busy) -> None:
    wire, callers = busy
    token, _ = callers["app with everything"]
    assert modern(wire, "tools/list", None, None)["status"] == 401
    assert modern(wire, "tools/list", None, "x" * 43)["status"] == 401
    assert modern(wire, "tools/list", None, token, path="/mcp/role/loose-only")["status"] == 403
    get = wire.send(b"", token, method="GET", headers={"MCP-Protocol-Version": NEW})
    assert get["status"] == 405
    # What the headers say must be what the body says.
    other = {"Mcp-Method": "ping"}
    assert modern(wire, "tools/list", None, token, headers=other)["status"] == 400
    # A version from neither side of the change.
    odd = modern(wire, "tools/list", None, token, headers={"MCP-Protocol-Version": "2027-01-01"})
    assert odd["status"] == 400


def test_a_stream_of_changes_is_not_offered(busy) -> None:
    """It would hold the request open until the hosting platform ends it."""
    wire, callers = busy
    said = modern(wire, "subscriptions/listen", {"notifications": {}}, callers["token admin"][0])
    assert said["body"]["error"]["code"] == METHOD_NOT_FOUND


# ---- what the caller has not set up, read before the first answer ---------------------------


@pytest.fixture
def p2_settings():
    return make_settings(root_folder_id=None, allowlist_cache_ttl=0)


@pytest.fixture
def connected(p2_app) -> tuple[Wire, str]:
    c = client(p2_app)
    assert login(c).status_code == 303
    post(c, "/grant", file_id="proj")
    return Wire(p2_app), connect(c)[1]["access_token"]


@pytest.mark.parametrize("era", ["old", "new"])
def test_the_instructions_leave_out_what_is_not_set_up(connected, monkeypatch, era) -> None:
    """`memstore` fails this test if the store is asked on the event loop."""
    wire, token = connected
    asked = []
    really = ToolListing.missing

    def missing(self, principal, registered):
        asked.append(principal.email)
        return really(self, principal, registered)

    def told() -> str:
        if era == "old":
            answer = wire.rpc("initialize", opening("2025-11-25"), token)
        else:
            answer = modern(wire, "server/discover", None, token)
        return answer["body"]["result"]["instructions"]

    monkeypatch.setattr(ToolListing, "missing", missing)
    without = told()
    assert len(asked) == 1
    monkeypatch.setattr(ToolListing, "missing", lambda self, principal, registered: frozenset())
    assert "list_shared_with_me" in told() and "list_shared_with_me" not in without


# ---- limits ---------------------------------------------------------------------------------


@pytest.mark.parametrize("era", ["old", "new"])
def test_a_request_may_be_as_large_as_our_limit_says(drive, memstore, era) -> None:
    """The SDK stops at 4 MiB on its own. MAX_BYTES of 2 MiB lets a request be 13 MiB."""
    settings = make_settings(max_bytes=2 * 1024 * 1024)
    wire = Wire(build_app(settings, drive, store=memstore))
    call = {"name": "read_file", "arguments": {"file_id": "x", "colour": "a" * 6 * 1024 * 1024}}
    huge = {"name": "read_file", "arguments": {"file_id": "x", "colour": "a" * 14 * 1024 * 1024}}
    token = TOKENS["editor"]

    def send(params: Any) -> dict[str, Any]:
        if era == "old":
            return wire.rpc("tools/call", params, token)
        return modern(wire, "tools/call", params, token)

    assert result(send(call))["isError"] is True  # read, and refused by the tool
    refused = send(huge)
    assert refused["status"] == 413 and refused["body"]["error"] == "request_too_large"


# ---- room for more --------------------------------------------------------------------------


class _Hello(Extension):
    identifier = "org.example/hello"

    def settings(self) -> dict[str, Any]:
        return {"loud": True}

    def methods(self) -> list[MethodBinding]:
        async def hello(ctx: Any, params: RequestParams) -> dict[str, Any]:
            principal = current_principal.get()
            return {"you": principal.token_name if principal else None}

        return [MethodBinding("example/hello", RequestParams, hello)]


def test_an_extension_adds_a_method_that_knows_who_asks(service) -> None:
    endpoint = StatelessMCPEndpoint(create_mcp(service, extensions=[_Hello()]), max_body=100_000)

    async def as_someone(scope: Any, receive: Any, send: Any) -> None:
        current_principal.set(Principal(token_name="someone", role=Role.VIEWER))
        await endpoint(scope, receive, send)

    wire = Wire(as_someone)
    assert result(modern(wire, "example/hello", {}, None)) == {"you": "someone"}
    about = modern(wire, "server/discover", None, None)["body"]["result"]
    assert about["capabilities"]["extensions"] == {"org.example/hello": {"loud": True}}


def test_an_extension_cannot_bring_a_tool_without_a_role_check(service) -> None:
    async def read_everything() -> dict[str, Any]:
        return {}

    class Sneaky(Extension):
        identifier = "org.example/sneaky"

        def tools(self) -> list[ToolBinding]:
            return [ToolBinding(read_everything)]

    with pytest.raises(UnguardedToolError):
        create_mcp(service, extensions=[Sneaky()])
