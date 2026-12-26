"""No request calls the store on the event loop, and no Activity row is lost for it.

A store call is a network round trip. Made on the event loop it holds up every other
request the instance is serving. The `memstore` fixture (tests/conftest.py) fails any test
in which one was made there; this file sends every POST form and the Terminal API through
it. An Activity row is written by code on the loop too, so it is kept until just before the
response is sent, which is what the last tests are about.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from scoped_drive_mcp import audit
from scoped_drive_mcp.auth import current_actor
from tests.conftest import OWNER_EMAIL, OffLoopStore
from tests.dash import client, csrf, login, post
from tests.terminal_helpers import bearer as terminal_bearer
from tests.terminal_helpers import connect_terminal
from tests.test_mcp_oauth import INIT, LIST, bearer, call_tool, connect, refresh


def test_the_fixture_notices_a_store_call_on_the_loop() -> None:
    store = OffLoopStore()

    async def on_the_loop() -> None:
        store.set("k", "v")
        await asyncio.to_thread(store.get, "k")

    asyncio.run(on_the_loop())
    assert store.on_loop == ["set"]


def test_an_assistants_calls_and_the_pages(p2_app) -> None:
    c = client(p2_app)
    login(c)
    post(c, "/grant", file_id="proj")
    client_id, tokens = connect(c)
    token = tokens["access_token"]
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 200
    assert c.post("/mcp", json=LIST, headers=bearer(token)).status_code == 200
    call_tool(c, token, "read_file", file_id="proj-notes")
    # A refused call and a refused token write their rows off the loop as well.
    refused = call_tool(c, token, "read_file", file_id="priv-secret")
    assert "access_required" in json.dumps(refused)
    assert c.post("/mcp", json=LIST, headers=bearer("x" * 43)).status_code == 401
    assert refresh(c, client_id, tokens["refresh_token"]).status_code == 200
    for page in ("/overview", "/files", "/connections", "/activity", "/inbox", "/admin"):
        assert c.get(page).status_code == 200


def test_the_terminal_api(p2_app) -> None:
    c = client(p2_app)
    login(c)
    issued = connect_terminal(c, role_id="read-only")
    key = terminal_bearer(issued)
    assert c.get("/api/terminal/policy", headers=key).status_code == 200
    row = {"event_id": uuid.uuid4().hex, "ts": 1.0, "agent": "a", "tool": "github/get_issue"}
    row |= {"decision": "allow", "reason": "ok", "role": "read-only"}
    sent = c.post("/api/terminal/audit", json={"rows": [row]}, headers=key)
    assert sent.json()["accepted"] == 1
    assert c.get("/api/terminal/checkpoint", headers=key).status_code == 200
    form = {"grant_type": "refresh_token", "refresh_token": issued["refresh_token"]}
    assert c.post("/api/terminal/token", data=form).status_code == 200
    for refused in ({"grant_type": "refresh_token", "refresh_token": "x"}, {"grant_type": "x"}):
        assert c.post("/api/terminal/token", data=refused).status_code == 400
    for path in ("/api/terminal/vault/list", "/api/terminal/vault/read", "/api/terminal/audit"):
        assert c.post(path, json={}).status_code == 401


# What a form is sent with: something that gets past the first check in as many as possible.
# Forms that only make sense in a real flow are covered where that flow is tested, with the
# same fixture.
FIELDS = {
    "action": "remove",
    "agent_role": "",
    "confirm": "yes",
    "date": "2030-01-01",
    "decision": "allow",
    "direct": "1",
    "email": "eve@example.com",
    "enabled": "on",
    "end": "17:00",
    "features_shown": "1",
    "file_id": "proj",
    "folder": "proj",
    "invite_code": "ABCD-EFGH",
    "issuer": "https://idp.example.com",
    "label": "Laptop",
    "level": "viewer",
    "name": "Name",
    "note": "a note",
    "patterns": "github/*",
    "peer": "eve@example.com",
    "person": "eve@example.com",
    "record": "on",
    "requests": "on",
    "role": "viewer",
    "scope": "file",
    "start": "09:00",
    "text": "hello",
    "url": "https://hooks.example.com/x",
    "value": "a value",
    "who": "all",
}


def posted_paths(routes) -> set[str]:
    found = {r.path for r in routes if "POST" in (getattr(r, "methods", None) or ())}
    return found.union(*(posted_paths(r.routes) for r in routes if hasattr(r, "routes")))


def test_every_form(p2_app) -> None:
    c = client(p2_app)
    login(c)
    post(c, "/grant", file_id="proj")
    _, tokens = connect(c)
    asked = call_tool(c, tokens["access_token"], "read_file", file_id="priv-secret")
    terminal = connect_terminal(c)
    ctx = p2_app.state.dashboard
    assert post(c, "/vault/add", name="KEY", value="v").status_code == 303
    held = current_actor.set(OWNER_EMAIL)
    try:
        ids = {
            "rid": asked["structuredContent"]["request_id"],
            "item_id": ctx.item_vault.items()[0].id,
            "grant_id": ctx.mcp_oauth.list_grants(OWNER_EMAIL)[0].id,
        }
    finally:
        current_actor.reset(held)
    ids |= {"terminal_id": terminal["terminal_id"], "role_id": "read-only", "key": "notion"}
    paths = sorted(posted_paths(p2_app.routes))
    assert len(paths) > 60
    token = csrf(c)
    for path in paths:
        at = path.replace(":str", "").replace("{n}", "0").replace("{action}", "revoke")
        for name, value in ids.items():
            at = at.replace("{" + name + "}", value)
        r = c.post(at, data={"csrf": token, **FIELDS, **ids})
        assert r.status_code < 500 and r.status_code != 403, f"{at}: {r.status_code} {r.text}"
        if "signed_out" in r.headers.get("location", ""):
            login(c)
            token = csrf(c)


def test_managing_a_connection(p2_app) -> None:
    c = client(p2_app)
    login(c)
    connect(c, role="editor")
    ctx = p2_app.state.dashboard
    grant_id = ctx.mcp_oauth.list_grants(OWNER_EMAIL)[0].id
    assert post(c, "/oauth/grants/role", grant_id=grant_id, role="viewer").status_code == 303
    assert post(c, "/oauth/grants/features", grant_id=grant_id, role="editor").status_code == 303
    assert post(c, "/oauth/grants/rename", grant_id=grant_id, name="Mine").status_code == 303
    assert post(c, "/oauth/grants/revoke", grant_id=grant_id).status_code == 303
    assert ctx.mcp_oauth.list_grants(OWNER_EMAIL) == []


# ---- Activity rows ------------------------------------------------------------------


class Written(list[str]):
    """What the Activity log was given, in order: whose row, which, and if on the loop."""

    def __call__(self, record: dict[str, Any]) -> None:
        try:
            asyncio.get_running_loop()
            where = " on the loop"
        except RuntimeError:
            where = ""
        self.append(f"{current_actor.get()}: {record['action']}{where}")


@pytest.fixture
def written(monkeypatch) -> Written:
    rows = Written()
    monkeypatch.setattr(audit, "_sinks", [rows])
    return rows


def say(person: str, what: str) -> None:
    token = current_actor.set(person)
    try:
        audit.audit_owner(what)
    finally:
        current_actor.reset(token)


def answer_to(handler: Callable[[Request], Awaitable[Response]], sent: Callable[[], None]) -> int:
    """Send one request to `handler`; `sent` is called as each part of the answer goes out."""
    app = audit.AuditRowsMiddleware(Starlette(routes=[Route("/", handler)]))

    async def watched(scope, receive, send) -> None:
        async def note_and_send(message) -> None:
            sent()
            await send(message)

        await app(scope, receive, note_and_send)

    return TestClient(watched, raise_server_exceptions=False).get("/").status_code


def test_rows_are_written_in_order_before_the_answer(written) -> None:
    async def handler(request: Request) -> Response:
        say("ann@example.com", "first")
        await asyncio.to_thread(say, "bob@example.com", "second")
        say("ann@example.com", "third")
        assert written == ["ann@example.com: first", "bob@example.com: second"]
        return Response("ok")

    seen: list[int] = []
    assert answer_to(handler, lambda: seen.append(len(written))) == 200
    assert seen == [3, 3]  # the answer's start, then its body
    assert written[2] == "ann@example.com: third"


def test_a_row_recorded_while_the_answer_is_streamed_is_written_before_it_ends(written) -> None:
    async def parts() -> AsyncIterator[bytes]:
        yield b"one"
        say("ann@example.com", "late")

    async def handler(request: Request) -> Response:
        return StreamingResponse(parts())

    seen: list[int] = []
    assert answer_to(handler, lambda: seen.append(len(written))) == 200
    assert seen == [0, 0, 1]


def test_a_row_is_written_when_the_request_fails(written) -> None:
    async def handler(request: Request) -> Response:
        say("ann@example.com", "before it failed")
        raise RuntimeError("boom")

    assert answer_to(handler, lambda: None) == 500
    assert written == ["ann@example.com: before it failed"]


def test_a_failing_log_does_not_fail_the_request(monkeypatch, written) -> None:
    def broken(record: dict[str, Any]) -> None:
        raise OSError("store unreachable")

    monkeypatch.setattr(audit, "_sinks", [broken, written])

    async def handler(request: Request) -> Response:
        say("ann@example.com", "seen")
        return Response("ok")

    assert answer_to(handler, lambda: None) == 200
    assert written == ["ann@example.com: seen"]


def test_outside_a_request_a_row_is_written_at_once(written) -> None:
    say("ann@example.com", "from a script")
    assert written == ["ann@example.com: from a script"]
