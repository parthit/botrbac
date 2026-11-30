"""Request bodies are capped per path, before and while they are read (bodylimit.py)."""

import json

import pytest
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from scoped_drive_mcp.bodylimit import DEFAULT_LIMIT, SMALL_LIMIT, BodyLimitMiddleware
from scoped_drive_mcp.server import MCP_PATH, body_limit_for


async def _echo(scope, receive, send) -> None:
    """Reads the whole body and says how long it was."""
    body = await Request(scope, receive).body()
    await JSONResponse({"read": len(body)})(scope, receive, send)


def _limited(limit: int, app=_echo) -> BodyLimitMiddleware:
    return BodyLimitMiddleware(app, lambda _path: limit)


async def _call(app, chunks: list[bytes], headers: list[tuple[bytes, bytes]] | None = None):
    """Send `chunks` as a POST body, straight through ASGI so no Content-Length is added.
    Returns (status, body, how many chunks the app side pulled)."""
    pending = list(chunks)
    pulled = 0
    sent: list[dict] = []

    async def receive() -> dict:
        nonlocal pulled
        if not pending:
            return {"type": "http.disconnect"}
        pulled += 1
        chunk = pending.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/x",
        "headers": headers or [],
        "query_string": b"",
    }
    await app(scope, receive, send)
    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert len(starts) == 1, sent
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return starts[0]["status"], body, pulled


def test_a_body_inside_the_limit_is_read_as_before() -> None:
    client = TestClient(_limited(10))
    response = client.post("/x", content=b"0123456789")
    assert response.status_code == 200
    assert response.json() == {"read": 10}


def test_a_declared_length_over_the_limit_is_refused_before_the_app_runs() -> None:
    ran = []

    async def app(scope, receive, send) -> None:
        ran.append(1)
        await _echo(scope, receive, send)

    client = TestClient(_limited(10, app))
    response = client.post("/x", content=b"0123456789a")
    assert response.status_code == 413
    assert response.json() == {"error": "request_too_large"}
    assert response.headers["cache-control"] == "no-store"
    assert ran == []


def test_requests_without_a_body_are_not_touched() -> None:
    client = TestClient(_limited(0))
    assert client.get("/x").status_code == 200


@pytest.mark.anyio
async def test_a_streamed_body_with_no_length_is_cut_off_at_the_limit() -> None:
    chunks = [b"a" * 6] * 50
    status, body, pulled = await _call(_limited(10), chunks)
    assert status == 413
    assert json.loads(body) == {"error": "request_too_large"}
    # Reading stopped at the chunk that crossed the limit: the other 48 were never pulled.
    assert pulled == 2


@pytest.mark.anyio
async def test_a_length_that_understates_the_body_does_not_get_past_the_limit() -> None:
    status, _body, pulled = await _call(
        _limited(10), [b"a" * 8, b"a" * 8, b"a" * 8], [(b"content-length", b"4")]
    )
    assert status == 413
    assert pulled == 2


@pytest.mark.anyio
async def test_the_apps_own_answer_to_a_cut_off_body_is_not_sent() -> None:
    async def app(scope, receive, send) -> None:
        try:
            await Request(scope, receive).body()
        except ClientDisconnect:
            await JSONResponse({"secret": "made from half a body"}, 500)(scope, receive, send)

    status, body, _pulled = await _call(_limited(10), [b"a" * 8, b"a" * 8])
    assert status == 413
    assert b"secret" not in body


@pytest.mark.anyio
async def test_an_app_that_raises_on_a_cut_off_body_still_gets_413() -> None:
    # _echo does not catch the ClientDisconnect that reading a cut-off body raises.
    status, _body, _pulled = await _call(_limited(10), [b"a" * 8, b"a" * 8])
    assert status == 413


@pytest.mark.anyio
async def test_an_error_unrelated_to_the_limit_is_not_swallowed() -> None:
    async def app(scope, receive, send) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await _call(_limited(10, app), [b"a"])


def test_each_path_gets_its_own_limit() -> None:
    limit = body_limit_for(5 * 1024 * 1024)
    assert limit("/grant") == DEFAULT_LIMIT
    assert limit("/api/terminal/device") == SMALL_LIMIT
    assert limit("/api/terminal/token") == SMALL_LIMIT
    # A tool call may carry MAX_BYTES of file content, base64 or JSON-escaped text.
    assert limit(MCP_PATH) > 5 * 1024 * 1024 * 4 // 3
    assert limit(f"{MCP_PATH}/role/research") == limit(MCP_PATH)
    assert limit("/mcpx") == DEFAULT_LIMIT
    # Routes with a refusal of their own keep room for it.
    assert limit("/shared/send") > 4_000_000
    assert limit("/shared/send/abc/piece/3") > 4 * 1024 * 1024
    assert limit("/shared/send/abc/finish") == DEFAULT_LIMIT
    assert limit("/api/terminal/audit") > 2 * 1024 * 1024
    assert limit("/oauth/token") >= 64 * 1024


def test_the_device_endpoint_refuses_a_large_body_without_reading_it(p2_app) -> None:
    client = TestClient(p2_app)
    big = b'{"hostname":"' + b"a" * (SMALL_LIMIT + 1) + b'"}'
    response = client.post(
        "/api/terminal/device", content=big, headers={"content-type": "application/json"}
    )
    assert response.status_code == 413
    # Like every other answer, the refusal carries the security headers.
    assert response.headers["x-content-type-options"] == "nosniff"
    ok = client.post("/api/terminal/device", json={"hostname": "laptop"})
    assert ok.status_code == 200


def test_a_dashboard_form_over_the_limit_is_refused(p2_app) -> None:
    client = TestClient(p2_app)
    response = client.post(
        "/grant",
        content=b"file_id=" + b"a" * (DEFAULT_LIMIT + 1),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 413


@pytest.mark.anyio
@pytest.mark.parametrize("length", [b"abc", b"-5", b"", b"1e3", b" 12x"])
async def test_a_content_length_that_is_not_a_size_leaves_the_counter_in_charge(length) -> None:
    status, body, pulled = await _call(
        _limited(10), [b"a" * 8, b"a" * 8, b"a" * 8], [(b"content-length", length)]
    )
    assert status == 413
    assert json.loads(body) == {"error": "request_too_large"}
    assert pulled == 2


@pytest.mark.anyio
async def test_a_bad_content_length_does_not_refuse_a_body_inside_the_limit() -> None:
    status, body, _pulled = await _call(
        _limited(10), [b"a" * 4, b"a" * 4], [(b"content-length", b"-5")]
    )
    assert status == 200
    assert json.loads(body) == {"read": 8}


@pytest.mark.anyio
async def test_an_answer_already_started_is_cut_short_not_finished() -> None:
    """A route that answers and then keeps reading: the status cannot become 413 any
    more, so the rest of its answer is dropped and nothing past the limit is used."""
    used: list[int] = []

    async def app(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first;", "more_body": True})
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            total += len(message.get("body") or b"")
        used.append(total)
        await send({"type": "http.response.body", "body": b"after-the-limit"})

    status, body, pulled = await _call(_limited(10, app), [b"a" * 8, b"a" * 8, b"a" * 8])
    assert status == 200
    assert body == b"first;"
    # The app saw only what arrived before the limit, and reading stopped there.
    assert used == [8]
    assert pulled == 2
