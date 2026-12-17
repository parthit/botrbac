"""Request ids (src/scoped_drive_mcp/observability.py): made or taken from the caller,
returned in a header, written on every log line of the request, shown on error pages."""

import json
import logging
import re

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from scoped_drive_mcp import observability as obs
from scoped_drive_mcp.errors import report_exception
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import MemoryStore
from tests.conftest import build_tree, make_settings
from tests.dash import mcp_call

HEX32 = re.compile(r"^[0-9a-f]{32}$")
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE}-00f067aa0ba902b7-01"
VERCEL_ID = "fra1::iad1::k8x2p-1733650000000-0a1b2c3d4e5f"


def lines(capsys, event: str | None = None) -> list[dict]:
    out = []
    for raw in capsys.readouterr().out.splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if isinstance(line, dict) and (event is None or line.get("event") == event):
            out.append(line)
    return out


@pytest.fixture
def app():
    return build_app(make_settings(), build_tree(), store=MemoryStore())


@pytest.fixture
def c(app):
    return TestClient(app, follow_redirects=False)


# ---- the id itself ----


def test_every_answer_carries_a_fresh_well_formed_id(c) -> None:
    seen = set()
    for path in ("/health", "/health/ready", "/login", "/no-such-page", "/mcp"):
        rid = c.get(path).headers["x-request-id"]
        assert HEX32.fullmatch(rid), (path, rid)
        seen.add(rid)
    assert len(seen) == 5


def test_a_w3c_trace_id_is_carried_beside_a_request_id_made_here(c, capsys) -> None:
    """A caller cannot choose the id on audit lines, or reuse another request's."""
    first = c.get("/health", headers={"traceparent": TRACEPARENT})
    second = c.get("/health", headers={"traceparent": TRACEPARENT})
    ids = [first.headers["x-request-id"], second.headers["x-request-id"]]
    assert TRACE not in ids and ids[0] != ids[1] and all(HEX32.fullmatch(i) for i in ids)
    one, two = lines(capsys, "http_request")
    assert [one["request_id"], two["request_id"]] == ids
    assert one["trace_id"] == two["trace_id"] == TRACE


def test_vercels_id_is_used_only_on_vercel(c, monkeypatch, capsys) -> None:
    headers = {"x-vercel-id": VERCEL_ID, "traceparent": TRACEPARENT}
    monkeypatch.delenv("VERCEL", raising=False)
    # Off Vercel anyone can send that header, so it is not believed.
    off = c.get("/health", headers=headers).headers["x-request-id"]
    assert off not in (VERCEL_ID, TRACE) and HEX32.fullmatch(off)
    monkeypatch.setenv("VERCEL", "1")
    assert c.get("/health", headers=headers).headers["x-request-id"] == VERCEL_ID
    last = lines(capsys, "http_request")[-1]
    assert last["request_id"] == VERCEL_ID and last["trace_id"] == TRACE


HOSTILE = [
    "",
    "00",
    "garbage",
    TRACEPARENT.upper(),
    f"01-{TRACE}-00f067aa0ba902b7-01",  # a version this does not know
    f"00-{'0' * 32}-00f067aa0ba902b7-01",  # the all-zero trace id is invalid
    f"00-{TRACE}-{'0' * 16}-01",
    f"00-{TRACE}-00f067aa0ba902b7-01-extra",
    f"00-{TRACE}-00f067aa0ba902b7-01\r\nSet-Cookie: x=1",
    f'00-{TRACE[:-1]}"-00f067aa0ba902b7-01',
    f"00-{TRACE}-00f067aa0ba902b7-01\n" + '{"event":"tool_call","decision":"allow"}',
    "00-" + "a" * 5000,
    "<script>alert(1)</script>",
]


@pytest.mark.parametrize("value", HOSTILE)
def test_a_malformed_traceparent_is_ignored(value: str) -> None:
    assert obs.trace_id_from(value) is None
    rid, trace = obs.ids_for([(b"traceparent", value.encode("latin-1"))], on_vercel=True)
    assert trace is None and HEX32.fullmatch(rid)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "x",
        "fra1",
        "fra1::iad1::abc\r\nX-Injected: 1",
        "fra1::iad1::abc def",
        'fra1::iad1::"quoted"',
        "fra1::iad1::<b>",
        "fra1::" + "a" * 200,
        "fra1::iad1::é",
        "::::",
    ],
)
def test_a_malformed_vercel_id_is_ignored(value: str) -> None:
    assert obs.vercel_id_from(value) is None
    rid, _ = obs.ids_for([(b"x-vercel-id", value.encode("utf-8"))], on_vercel=True)
    assert HEX32.fullmatch(rid)


def test_hostile_header_values_never_reach_the_response_or_the_log(c, monkeypatch, capsys) -> None:
    """Sent as raw bytes, past what an HTTP client would let through."""
    monkeypatch.setenv("VERCEL", "1")
    app = c.app
    sent: list[dict] = []

    async def run(headers: list[tuple[bytes, bytes]]) -> None:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/health",
            "raw_path": b"/health",
            "query_string": b"",
            "headers": headers,
            "server": ("testserver", 80),
            "client": ("203.0.113.9", 1234),
            "scheme": "http",
            "http_version": "1.1",
        }

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict) -> None:
            sent.append(message)

        await app(scope, receive, send)

    import anyio

    for bad in (
        b"00-" + TRACE.encode() + b"-00f067aa0ba902b7-01\r\nx-evil: 1",
        b"fra1::iad1::abc\r\nx-evil: 1",
        b"\xff\xfe\x00",
    ):
        sent.clear()
        anyio.run(run, [(b"traceparent", bad), (b"x-vercel-id", bad)])
        start = sent[0]
        ids = [v for k, v in start["headers"] if k == b"x-request-id"]
        assert len(ids) == 1 and HEX32.fullmatch(ids[0].decode())
        assert all(b"evil" not in k + v and b"\r" not in v for k, v in start["headers"])
    out = capsys.readouterr().out
    assert "evil" not in out


def test_the_first_of_two_traceparent_headers_wins_and_both_must_be_valid_alone() -> None:
    other = "0af7651916cd43dd8448eb211c80319c"
    rid, trace = obs.ids_for(
        [
            (b"TraceParent", TRACEPARENT.encode()),
            (b"traceparent", f"00-{other}-00f067aa0ba902b7-01".encode()),
        ],
        on_vercel=False,
    )
    assert trace == TRACE and rid != TRACE and HEX32.fullmatch(rid)


# ---- every line of the request carries it ----


def test_audit_and_metric_lines_of_one_tool_call_share_the_request_id(c, capsys) -> None:
    capsys.readouterr()
    mcp_call(c, "read_file", file_id="notes-txt")
    found = lines(capsys)
    by_event = {line["event"]: line for line in found}
    assert {"tool_call", "tool_metric", "http_request"} <= set(by_event)
    ids = {line["request_id"] for line in found}
    assert len(ids) == 1 and HEX32.fullmatch(ids.pop())


def test_two_requests_never_share_an_id(c, capsys) -> None:
    capsys.readouterr()
    mcp_call(c, "read_file", file_id="notes-txt")
    mcp_call(c, "read_file", file_id="notes-txt")
    audits = lines(capsys, "tool_call")
    assert len(audits) == 2 and audits[0]["request_id"] != audits[1]["request_id"]


def test_an_auth_failure_line_carries_the_id(c, capsys) -> None:
    capsys.readouterr()
    r = c.post("/mcp", json={}, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    (line,) = lines(capsys, "auth")
    assert line["request_id"] == r.headers["x-request-id"]


def test_a_refused_request_says_what_the_caller_called_itself(c, capsys, monkeypatch) -> None:
    """ "Who was this?" needs an answer afterwards: the caller's own name for itself, cut to
    plain text, and the country only when the host (not the caller) reports it."""
    monkeypatch.delenv("VERCEL", raising=False)
    capsys.readouterr()
    hostile = "SofyaBot/1.0 (+https://sofya.co/bot)\x1b[31m\u00e9 " + "x" * 500
    sent = {"User-Agent": hostile.encode("latin-1"), "X-Vercel-IP-Country": "DE"}
    assert c.get("/mcp", headers=sent).status_code == 401
    (line,) = lines(capsys, "auth")
    assert line["reason"] == "missing_token"
    assert line["agent"].startswith("SofyaBot/1.0 (+https://sofya.co/bot) [31m x")
    assert len(line["agent"]) == 120 and line["agent"].isascii() and line["agent"].isprintable()
    # Off Vercel the country header is whatever the caller typed, so it is not recorded.
    assert "country" not in line

    monkeypatch.setenv("VERCEL", "1")
    for country, kept in (("de", "DE"), ("Germany<b>", None)):
        capsys.readouterr()
        r = c.post(
            "/mcp",
            json={},
            headers={"Authorization": "Bearer nope", "X-Vercel-IP-Country": country},
        )
        assert r.status_code == 401
        (line,) = lines(capsys, "auth")
        assert line["reason"] == "invalid_token" and line.get("country") == kept


def test_a_tool_call_outside_a_request_writes_its_audit_line_only(app, capsys) -> None:
    import anyio

    from scoped_drive_mcp.auth import Principal, current_principal
    from scoped_drive_mcp.config import Role

    async def call() -> None:
        current_principal.set(Principal("direct", Role("viewer")))
        await app.state.mcp.call_tool("read_file", {"file_id": "notes-txt"})

    capsys.readouterr()
    anyio.run(call)
    (only,) = lines(capsys)
    assert only["event"] == "tool_call" and "request_id" not in only
    assert obs.current_request_id() is None


def test_log_records_get_the_request_id(c, caplog) -> None:
    obs.install_log_record_ids()
    obs.install_log_record_ids()  # twice is the same as once
    with caplog.at_level(logging.WARNING):
        r = c.post("/mcp", json={}, headers={"Authorization": "Bearer nope"})
        logging.getLogger("outside").warning("not in a request")
    assert caplog.records[-1].request_id == "-"
    assert all(hasattr(record, "request_id") for record in caplog.records)
    assert r.headers["x-request-id"]


# ---- errors shown to people ----


def _failing_app(**kwargs) -> Starlette:
    async def boom(request: Request) -> PlainTextResponse:
        raise RuntimeError("secret detail: payroll-zebra.txt for alice@example.com")

    async def caught(request: Request) -> JSONResponse:
        try:
            raise ValueError("payroll-zebra.txt")
        except ValueError as exc:
            report_exception(exc, where="dashboard")
        return JSONResponse({"ok": False}, status_code=500)

    return Starlette(
        routes=[Route("/boom", boom, methods=["GET", "POST"]), Route("/caught", caught)],
        middleware=[Middleware(obs.ObservabilityMiddleware, **kwargs)],
        exception_handlers={500: obs.server_error},
    )


def test_an_unhandled_exception_is_one_error_line_and_a_500_with_the_id(capsys) -> None:
    c = TestClient(_failing_app(), raise_server_exceptions=False)
    r = c.post("/boom", content=b"the request body: hunter2")
    assert r.status_code == 500
    rid = r.headers["x-request-id"]
    assert r.text == f"Internal Server Error\nReference: {rid}"
    # This answer is made outside the middleware that adds the security headers.
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["cache-control"] == "no-store"
    out = capsys.readouterr().out
    found = [json.loads(raw) for raw in out.splitlines()]
    errors = [line for line in found if line["event"] == "error"]
    assert errors == [
        {
            "ts": errors[0]["ts"],
            "event": "error",
            "v": 1,
            "request_id": rid,
            "where": "request",
            "error_class": "RuntimeError",
        }
    ]
    (request_line,) = [line for line in found if line["event"] == "http_request"]
    assert request_line["outcome"] == "exception" and request_line["status"] == 500
    assert request_line["error_class"] == "RuntimeError" and request_line["request_id"] == rid
    # Not the message, not the body.
    for secret in ("zebra", "alice", "hunter2", "secret detail"):
        assert secret not in out


def test_the_middleware_does_not_swallow_the_exception() -> None:
    c = TestClient(_failing_app())
    with pytest.raises(RuntimeError, match="secret detail"):
        c.get("/boom")


def test_a_reported_exception_writes_its_class_and_the_id(capsys) -> None:
    c = TestClient(_failing_app())
    r = c.get("/caught")
    (line,) = lines(capsys, "error")
    assert line["where"] == "dashboard" and line["error_class"] == "ValueError"
    assert line["request_id"] == r.headers["x-request-id"]
    assert "zebra" not in json.dumps(line)


def test_the_error_page_and_json_error_show_the_reference(p2_app, monkeypatch) -> None:
    from scoped_drive_mcp.pages import admin as admin_module
    from tests.dash import client, login

    c = client(p2_app)
    login(c)

    def broken(*args, **kwargs):
        raise RuntimeError("store is away")

    monkeypatch.setattr(admin_module, "operations_summary", broken)
    r = c.get("/admin")
    assert r.status_code == 500
    rid = r.headers["x-request-id"]
    assert f"<code>{rid}</code>" in r.text and 'id="error-reference"' in r.text
    as_json = c.get("/admin", headers={"Accept": "application/json"})
    assert as_json.status_code == 500
    assert as_json.json()["request_id"] == as_json.headers["x-request-id"]
    # A page that is simply not there is not a report: no reference on it.
    assert "error-reference" not in c.get("/no-such-page").text


def test_an_internal_tool_error_names_the_reference(c, monkeypatch) -> None:
    from tests.conftest import FakeDrive
    from tests.dash import MCP_HEADERS
    from tests.test_app import auth

    def boom(self, *args, **kwargs):
        raise RuntimeError("zebra")

    monkeypatch.setattr(FakeDrive, "list_files", boom)
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "search_files", "arguments": {"query": "x"}},
    }
    r = c.post("/mcp", json=body, headers={**MCP_HEADERS, **auth("viewer")})
    payload = r.json()["result"]["structuredContent"]
    assert payload["error"] == "internal_error"
    assert payload["message"].endswith(f"{r.headers['x-request-id']}.")
    assert "zebra" not in r.text


def test_status_codes_and_bodies_are_unchanged_by_the_middleware(app) -> None:
    """The same app without the middleware answers the same, header aside."""
    bare = Starlette(routes=app.routes)
    with_mw = TestClient(app, follow_redirects=False)
    without = TestClient(bare, follow_redirects=False)
    for method, path in (
        ("GET", "/health"),
        ("GET", "/health/ready"),
        ("GET", "/mcp"),
        ("POST", "/mcp"),
        ("GET", "/internal/sweep"),
    ):
        a, b = with_mw.request(method, path), without.request(method, path)
        assert (a.status_code, a.content) == (b.status_code, b.content), path
