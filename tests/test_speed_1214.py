"""Speed audit of 2026-12-14: the tool list an assistant reads, and which public pages
the CDN may keep."""

import json

import pytest
from mcp.types import Tool as MCPTool

from scoped_drive_mcp.rendering import PUBLIC_PAGE_CACHE
from scoped_drive_mcp.server import _plain_optionals, _without_titles, lean_tool
from scoped_drive_mcp.tool_families import _ONLY_WITH
from tests.conftest import make_settings
from tests.dash import client, login, post
from tests.test_mcp_oauth import INIT, LIST, bearer, call_tool, connect


@pytest.fixture
def p2_settings():
    return make_settings(root_folder_id=None)


@pytest.fixture
def connected(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    post(c, "/grant", file_id="proj")
    _, tokens = connect(c)
    token = tokens["access_token"]
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 200
    return c, token


def _listed(c, token) -> tuple[list[dict], int]:
    r = c.post("/mcp", json=LIST, headers=bearer(token))
    assert r.status_code == 200
    text = r.text
    data = json.loads(text[text.index("{") :])
    return data["result"]["tools"], len(text)


# ---- the tool list ------------------------------------------------------------------


def test_titles_go_and_an_argument_called_title_stays() -> None:
    schema = {
        "title": "start_planArguments",
        "type": "object",
        "required": ["title"],
        "properties": {
            "title": {"title": "Title", "type": "string", "description": "The plan's name."},
            "steps": {
                "title": "Steps",
                "type": "array",
                "items": {"title": "Step", "anyOf": [{"type": "string", "title": "S"}]},
            },
        },
        "$defs": {"Step": {"title": "Step", "type": "object", "properties": {}}},
    }
    lean = _without_titles(schema)
    assert lean == {
        "type": "object",
        "required": ["title"],
        "properties": {
            "title": {"type": "string", "description": "The plan's name."},
            "steps": {"type": "array", "items": {"anyOf": [{"type": "string"}]}},
        },
        "$defs": {"Step": {"type": "object", "properties": {}}},
    }
    # The schema a tool was registered with is not changed.
    assert schema["properties"]["title"]["title"] == "Title"


def test_an_output_schema_that_says_something_is_kept() -> None:
    empty = {"type": "object", "additionalProperties": True, "title": "xDictOutput"}
    real = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    base = {"name": "x", "inputSchema": {"type": "object", "properties": {}}}
    assert lean_tool(MCPTool(**base, outputSchema=empty)).outputSchema is None
    assert lean_tool(MCPTool(**base, outputSchema=real)).outputSchema == real
    assert lean_tool(MCPTool(**base)).outputSchema is None


def test_the_listed_tools_keep_their_arguments_and_lose_the_padding(
    connected, p2_app, everything_set_up
) -> None:
    c, token = connected
    tools, size = _listed(c, token)
    registered = {t.name: t for t in p2_app.state.mcp._tool_manager.list_tools()}
    assert tools and {t["name"] for t in tools} <= set(registered)
    for tool in tools:
        full = registered[tool["name"]].parameters
        schema = tool["inputSchema"]
        args = schema.get("properties", {})
        # What a merged tool takes on top (tool_families.py) is tested in test_tool_surface.
        merged = "service" in args and "service" not in full["properties"]
        if merged:
            for name in {"service", "owner", "content_base64"} - set(full["properties"]):
                args.pop(name, None)
        # An argument only a connection with another switch can use is left out, and works.
        left = set(full["properties"]) - set(args)
        assert left <= {arg for name, arg in _ONLY_WITH if name == tool["name"]}, tool["name"]
        # The same arguments, required ones, types and descriptions.
        needed = set(full.get("required", []))
        assert set(schema.get("required", [])) == needed - ({"content"} if merged else set())
        for name, arg in schema.get("properties", {}).items():
            assert arg == _plain_optionals(_without_titles(full))["properties"][name]
            assert not isinstance(arg.get("title"), str)
        assert not isinstance(schema.get("title"), str)
        assert tool["description"].startswith(registered[tool["name"]].description)
        assert merged or tool["description"] == registered[tool["name"]].description
        assert tool["annotations"]
    plan = next(t for t in tools if t["name"] == "start_plan")
    assert "title" in plan["inputSchema"]["properties"]
    # 48.4 KB before that audit for the same connection, with everything set up.
    assert size < 38_500, (
        f"tools/list is {size} bytes, over its 38,500-byte budget: shorten tool descriptions, "
        "or raise the budget here and say why in the commit"
    )


def test_a_tool_still_answers_with_structured_content(connected) -> None:
    c, token = connected
    result = call_tool(c, token, "get_metadata", file_id="proj-notes")
    assert result["structuredContent"]["id"] == "proj-notes"
    r = c.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "get_metadata", "arguments": {"file_id": "proj-notes"}},
        },
        headers=bearer(token),
    )
    body = json.loads(r.text[r.text.index("{") :])["result"]
    assert body["structuredContent"]["id"] == "proj-notes" and not body.get("isError")


# ---- which pages the CDN may keep ---------------------------------------------------


@pytest.mark.parametrize(
    "path", ["/terms", "/privacy", "/robots.txt", "/llms.txt", "/docs", "/faq"]
)
def test_a_public_page_with_no_session_may_be_kept_by_the_cdn(p2_app, path) -> None:
    r = client(p2_app).get(path)
    assert r.status_code == 200
    assert r.headers["cache-control"] == PUBLIC_PAGE_CACHE
    assert "set-cookie" not in r.headers
    # Vercel's CDN keeps nothing whose `Vary` names Cookie, and the session middleware
    # adds that to any response that read the session. On the first deploy the guides
    # carried it and were never kept.
    assert "cookie" not in r.headers.get("vary", "").lower()
    # Browsers ask again every time; only the CDN keeps it, and only briefly.
    assert "max-age=0" in PUBLIC_PAGE_CACHE and "s-maxage=300" in PUBLIC_PAGE_CACHE


def test_a_signed_in_persons_guide_page_is_never_kept(p2_app) -> None:
    c = client(p2_app)
    assert login(c).status_code == 303
    r = c.get("/docs")
    assert r.status_code == 200 and "owner@example.com" in r.text
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "path", ["/", "/login", "/overview", "/files", "/connections", "/health", "/sitemap.xml"]
)
def test_everything_else_is_as_it_was(p2_app, path) -> None:
    c = client(p2_app)
    for signed_in in (False, True):
        if signed_in:
            assert login(c).status_code == 303
        cache = c.get(path).headers.get("cache-control", "")
        assert "s-maxage" not in cache and "public" not in cache, (path, signed_in, cache)


def test_a_page_that_was_not_found_is_not_kept(p2_app) -> None:
    r = client(p2_app).get("/docs/no-such-guide")
    assert r.status_code == 404 and r.headers["cache-control"] == "no-store"


# ---- nothing waits on the store on the event loop -----------------------------------


def test_no_store_round_trip_runs_on_the_event_loop(p2_app, monkeypatch) -> None:
    """A store call is a network round trip. Made on the event loop it holds up every
    other request the instance is serving: the Activity row of each tool call used to
    be, so forty calls at once took forty round trips in a row."""
    import asyncio

    from scoped_drive_mcp.store import PrefixedStore

    on_loop: list[str] = []

    def loop_running() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    real_getattr = PrefixedStore.__getattr__
    real_log_row = PrefixedStore.log_row
    real_read_many = PrefixedStore.read_many

    def watching_getattr(self, name):
        call = real_getattr(self, name)
        if not callable(call):
            return call

        def watched(*args, **kwargs):
            if loop_running():
                on_loop.append(name)
            return call(*args, **kwargs)

        return watched

    def watching_log_row(self, *args, **kwargs):
        if loop_running():
            on_loop.append("log_row")
        return real_log_row(self, *args, **kwargs)

    def watching_read_many(self, reads):
        if loop_running():
            on_loop.append("read_many")
        return real_read_many(self, reads)

    c = client(p2_app)
    assert login(c).status_code == 303
    post(c, "/grant", file_id="proj")
    _, tokens = connect(c)
    token = tokens["access_token"]
    monkeypatch.setattr(PrefixedStore, "__getattr__", watching_getattr)
    monkeypatch.setattr(PrefixedStore, "log_row", watching_log_row)
    monkeypatch.setattr(PrefixedStore, "read_many", watching_read_many)
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 200
    assert c.post("/mcp", json=LIST, headers=bearer(token)).status_code == 200
    call_tool(c, token, "read_file", file_id="proj-notes")
    call_tool(c, token, "list_allowed")
    # A refused call and a refused token write their rows off the loop as well.
    refused = c.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"file_id": "priv-secret"}},
        },
        headers=bearer(token),
    )
    assert refused.status_code == 200 and "access_required" in refused.text
    assert c.post("/mcp", json=LIST, headers=bearer("x" * 43)).status_code == 401
    for page in ("/overview", "/files", "/connections", "/activity", "/inbox"):
        assert c.get(page).status_code == 200
    assert on_loop == []


@pytest.mark.parametrize("path", ["/docs", "/faq", "/about", "/docs/security"])
def test_the_page_the_cdn_keeps_is_the_one_a_signed_out_visitor_always_got(p2_app, path) -> None:
    """A visitor with no session cookie gets the page built without the session. One
    whose cookie holds no sign-in gets it built with the session, as before. Both read
    the same."""
    fresh = client(p2_app).get(path)
    visitor = client(p2_app)
    assert visitor.get("/auth/login").status_code == 303  # leaves a session cookie
    assert visitor.cookies.get("__Host-sdm_session") or visitor.cookies.get("sdm_session")
    with_cookie = visitor.get(path)
    assert fresh.status_code == with_cookie.status_code == 200
    assert with_cookie.headers["cache-control"] == "no-store"
    assert fresh.text == with_cookie.text
