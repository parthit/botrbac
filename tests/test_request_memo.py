"""The stored Drive sign-in is read once per request, and never kept past the request.

Within one request (one tool call, one dashboard page) the first read of a person's
stored sign-in is reused. These tests pin both halves: the saving, and that nothing
outlives the request, so a disconnect is seen by the very next one on the same app.
"""

import contextvars
import threading

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from scoped_drive_mcp import request_memo
from scoped_drive_mcp.auth import current_actor
from scoped_drive_mcp.drive_client import FOLDER_MIME, BotNotConnectedError, RoutingDriveClient
from scoped_drive_mcp.request_memo import DRIVE_SIGN_IN, RequestMemoMiddleware, forget, recall
from scoped_drive_mcp.store import KEY_PREFIX
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import MCP_HEADERS, client, csrf, login, post
from tests.test_multi_user import CAROL, _app, _grok, _mcp
from tests.test_round_trips import TripCounter

EVE_VAULT = f"{KEY_PREFIX}u:{EVE}:vault:owner_refresh_token"
ADMIN_VAULT = f"{KEY_PREFIX}vault:owner_refresh_token"


@pytest.fixture
def memstore() -> TripCounter:
    return TripCounter()


def _reads(memstore: TripCounter, key: str) -> int:
    return sum(1 for trip in memstore.trips if trip == f"get {key}")


def _deep_file(world) -> str:
    """A file five folders down in Eve's Drive: a cold scope walk is one Drive call a level."""
    parent = "eve-root"
    for level in range(5):
        world.add(f"eve-level-{level}", f"Level {level}", FOLDER_MIME, [parent], owner=EVE)
        parent = f"eve-level-{level}"
    world.add("eve-deep", "deep.txt", "text/plain", [parent], b"deep text", owner=EVE)
    return "eve-deep"


def _eve_with_an_app(world, memstore, oauth):
    file_id = _deep_file(world)
    app = _app(world, memstore, oauth)
    eve = client(app)
    assert login(eve, "eve-code").status_code == 303
    assert post(eve, "/grant", file_id="eve-level-0").status_code == 303
    return app, eve, _grok(eve, "Grok Eve"), file_id


# ---- the saving ---------------------------------------------------------------


def test_a_tool_call_reads_the_stored_sign_in_once_for_all_its_drive_calls(
    world, memstore, oauth
) -> None:
    _, eve, token, file_id = _eve_with_an_app(world, memstore, oauth)
    memstore.trips.clear()
    result = _mcp(eve, token, "read_file", file_id=file_id)
    assert result["structuredContent"]["content"] == "deep text"
    # Two reads: checking that the bearer's person still has a sign-in (never
    # remembered), then one for the Drive calls of this request. Before, each of the
    # file lookup, the folder walk and the download read it again.
    assert _reads(memstore, EVE_VAULT) == 2, memstore.trips
    # Every request still makes its own reads.
    memstore.trips.clear()
    assert _mcp(eve, token, "read_file", file_id=file_id)["isError"] is False
    assert _reads(memstore, EVE_VAULT) == 2, memstore.trips


def test_a_dashboard_page_reads_the_stored_sign_in_once(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    admin = client(app)
    assert login(admin).status_code == 303
    admin.get("/overview")  # drop flashes
    for page in ("/overview", "/files", "/activity", "/connections", "/settings"):
        memstore.trips.clear()
        assert admin.get(page).status_code == 200
        assert _reads(memstore, ADMIN_VAULT) == 1, (page, memstore.trips)


# ---- nothing outlives the request ----------------------------------------------


def test_a_disconnect_is_seen_by_the_next_request_on_the_same_app(world, memstore, oauth) -> None:
    app, eve, token, file_id = _eve_with_an_app(world, memstore, oauth)
    assert _mcp(eve, token, "read_file", file_id=file_id)["isError"] is False
    gone = eve.post("/connect/google_drive/disconnect", data={"csrf": csrf(eve, "/connections")})
    assert gone.status_code == 303
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"file_id": file_id}},
    }
    refused = eve.post(
        "/mcp", json=body, headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    )
    assert refused.status_code == 401, refused.text
    assert "deep text" not in refused.text
    assert not app.state.dashboard.directory.has_owner_refresh(EVE)


def test_a_sign_in_removed_behind_the_apps_back_is_seen_by_the_next_request(
    world, memstore, oauth
) -> None:
    # Another warm instance handled the disconnect: this one only sees the store change.
    # Nothing here calls forget() or invalidate(), so only the memo's lifetime protects.
    app, eve, token, file_id = _eve_with_an_app(world, memstore, oauth)
    assert _mcp(eve, token, "read_file", file_id=file_id)["isError"] is False
    router = app.state.service.drive
    with_eve = current_actor.set(EVE)
    try:
        assert router.get_file(file_id, "id")["id"] == file_id  # outside a request: a read
        memstore.delete(EVE_VAULT)
        with pytest.raises(BotNotConnectedError):
            router.get_file(file_id, "id")
    finally:
        current_actor.reset(with_eve)
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"file_id": file_id}},
    }
    refused = eve.post(
        "/mcp", json=body, headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    )
    assert refused.status_code == 401, refused.text


def _router_app(tokens: dict[str, str | None], seen: list[contextvars.Context]):
    """A bare app: each request asks the router for the same account's client three times."""
    asked: list[str] = []

    def token_for(email: str) -> str | None:
        asked.append(email)
        return tokens.get(email)

    router = RoutingDriveClient(object(), None, token_for, lambda token: ("client", token))

    async def use(request):
        who = request.query_params["as"]
        reset = current_actor.set(who)
        try:
            clients = []
            for _ in range(3):
                try:
                    clients.append(router._client()[1])
                except BotNotConnectedError:
                    clients.append(None)
            seen.append(contextvars.copy_context())
            return JSONResponse(clients)
        finally:
            current_actor.reset(reset)

    app = Starlette(routes=[Route("/use", use)], middleware=[Middleware(RequestMemoMiddleware)])
    return TestClient(app), asked, router


def test_the_router_asks_once_per_request_and_again_on_the_next() -> None:
    tokens: dict[str, str | None] = {EVE: "rt-eve-1"}
    seen: list[contextvars.Context] = []
    c, asked, _ = _router_app(tokens, seen)
    assert c.get("/use", params={"as": EVE}).json() == ["rt-eve-1"] * 3
    assert asked == [EVE]
    # The same warm app, the next request: the store is asked again, so a changed or
    # removed sign-in is what this request gets.
    tokens[EVE] = "rt-eve-2"
    assert c.get("/use", params={"as": EVE}).json() == ["rt-eve-2"] * 3
    tokens[EVE] = None
    assert c.get("/use", params={"as": EVE}).json() == [None] * 3
    # "Not connected" is never remembered: each of the three calls asked.
    assert asked == [EVE, EVE, EVE, EVE, EVE]
    # And what a finished request remembered is gone, even for a thread that still
    # holds that request's context.
    for context in seen:
        memo = context[request_memo._current]
        assert memo is not None and memo.values == {}
    assert request_memo._current.get() is None


def test_one_request_never_hands_one_account_the_others_sign_in() -> None:
    tokens: dict[str, str | None] = {EVE: "rt-eve", CAROL: "rt-carol"}
    asked: list[str] = []

    def token_for(email: str) -> str | None:
        asked.append(email)
        return tokens.get(email)

    router = RoutingDriveClient(object(), None, token_for, lambda token: ("client", token))

    async def both(_request):
        out = []
        for who in (EVE, CAROL, EVE, CAROL):
            reset = current_actor.set(who)
            try:
                out.append(router._client()[1])
            finally:
                current_actor.reset(reset)
        return JSONResponse(out)

    app = Starlette(routes=[Route("/both", both)], middleware=[Middleware(RequestMemoMiddleware)])
    assert TestClient(app).get("/both").json() == ["rt-eve", "rt-carol", "rt-eve", "rt-carol"]
    assert asked == [EVE, CAROL]


def test_outside_a_request_nothing_is_remembered() -> None:
    calls: list[int] = []

    def read() -> int:
        calls.append(1)
        return len(calls)

    assert recall((DRIVE_SIGN_IN, "x"), read) == 1
    assert recall((DRIVE_SIGN_IN, "x"), read) == 2
    forget(DRIVE_SIGN_IN)  # nothing to forget, and no error


def test_a_write_in_the_same_request_is_read_back(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    vault = app.state.dashboard.vault
    ctx = app.state.dashboard
    out: dict[str, object] = {}

    async def change(_request):
        reset = current_actor.set(OWNER_EMAIL)
        try:
            out["before"] = ctx.drive_connected()
            vault.clear_owner()
            out["cleared"] = ctx.drive_connected()
            vault.set_owner("rt-new", OWNER_EMAIL, "https://www.googleapis.com/auth/drive.file")
            out["set"] = ctx.owner_drive_and_token()[1]
        finally:
            current_actor.reset(reset)
        return JSONResponse({})

    admin = client(app)
    assert login(admin).status_code == 303
    inner = Starlette(
        routes=[Route("/change", change)], middleware=[Middleware(RequestMemoMiddleware)]
    )
    assert TestClient(inner).get("/change").status_code == 200
    assert out == {"before": True, "cleared": False, "set": "rt-new"}


def test_one_requests_threads_share_one_read() -> None:
    calls: list[int] = []
    results: list[int] = []

    def read() -> int:
        calls.append(1)
        return 7

    async def fan_out(_request):
        context = contextvars.copy_context()
        threads = [
            threading.Thread(
                target=lambda: results.append(
                    context.copy().run(recall, (DRIVE_SIGN_IN, "k"), read)
                )
            )
            for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return JSONResponse({})

    app = Starlette(routes=[Route("/fan", fan_out)], middleware=[Middleware(RequestMemoMiddleware)])
    assert TestClient(app).get("/fan").status_code == 200
    assert results == [7] * 8 and len(calls) == 1


def test_a_context_kept_past_its_request_reads_fresh_every_time() -> None:
    # Whatever still runs under a finished request's context (a thread that outlived
    # it) must not start a memo of its own there: each call reads the store.
    kept: list[contextvars.Context] = []
    stored = {"value": "first"}
    calls: list[int] = []

    def read() -> str:
        calls.append(1)
        return stored["value"]

    key = (DRIVE_SIGN_IN, "token", EVE)

    async def hold(_request):
        assert recall(key, read) == "first"
        assert recall(key, read) == "first" and len(calls) == 1  # within the request: kept
        kept.append(contextvars.copy_context())
        return JSONResponse({})

    app = Starlette(routes=[Route("/hold", hold)], middleware=[Middleware(RequestMemoMiddleware)])
    assert TestClient(app).get("/hold").status_code == 200
    stale = kept[0]
    memo = stale[request_memo._current]
    assert memo is not None and memo.closed and memo.values == {}
    assert stale.run(recall, key, read) == "first"
    stored["value"] = "second"
    assert stale.run(recall, key, read) == "second"
    assert len(calls) == 3 and memo.values == {}
    stale.run(forget, DRIVE_SIGN_IN)  # nothing to do, and no error
    assert memo.values == {}
