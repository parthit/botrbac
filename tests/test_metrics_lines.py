"""The metric log lines (src/scoped_drive_mcp/observability.py): a fixed schema, a small
set of values per field, and never anything personal."""

import json

import pytest
from starlette.testclient import TestClient

from scoped_drive_mcp import observability as obs
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import MemoryStore
from tests.conftest import OWNER_EMAIL, ROOT, TOKENS, build_tree, make_settings
from tests.dash import MCP_HEADERS

FILE_NAME = "payroll-zebra-7781.txt"
FILE_ID = "zebra-file-id-4242"
FILE_TEXT = b"salary of quokka-9913 is confidential"
QUERY = "zebra-7781"
OTHER_EMAIL = "alice.wombat@example.net"

HTTP_FIELDS = {
    "ts",
    "event",
    "v",
    "request_id",
    "trace_id",
    "method",
    "route",
    "status",
    "outcome",
    "duration_ms",
    "store_ops",
    "upstream",
    "upstream_ms",
    "upstream_calls",
    "error_class",
}
TOOL_FIELDS = {
    "ts",
    "event",
    "v",
    "request_id",
    "trace_id",
    "call",
    "tool",
    "role",
    "outcome",
    "duration_ms",
    "store_ops",
    "upstream",
    "upstream_ms",
    "upstream_calls",
    "error_class",
}
METRIC_EVENTS = ("http_request", "tool_metric", "error")


def read_lines(capsys) -> list[dict]:
    out = []
    for raw in capsys.readouterr().out.splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if isinstance(line, dict):
            out.append(line)
    return out


@pytest.fixture
def drive():
    d = build_tree()
    d.add(FILE_ID, FILE_NAME, "text/plain", [ROOT], FILE_TEXT)
    return d


@pytest.fixture
def c(drive):
    app = build_app(make_settings(), drive, store=MemoryStore())
    return TestClient(app, follow_redirects=False)


def call(c: TestClient, tool: str, role: str = "viewer", **arguments):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {TOKENS[role]}"}
    return c.post("/mcp", json=body, headers=headers)


def metric(lines: list[dict], event: str) -> list[dict]:
    return [line for line in lines if line.get("event") == event]


# ---- schema ----


def test_a_tool_call_writes_one_tool_line_and_one_request_line(c, capsys) -> None:
    capsys.readouterr()
    r = call(c, "read_file", file_id=FILE_ID)
    assert "quokka-9913" in r.text  # the call really returned the file
    lines = read_lines(capsys)
    (tool,) = metric(lines, "tool_metric")
    (http,) = metric(lines, "http_request")
    assert set(tool) <= TOOL_FIELDS and set(http) <= HTTP_FIELDS
    assert tool["v"] == http["v"] == obs.SCHEMA_VERSION == 1
    assert {k: tool[k] for k in ("call", "tool", "role", "outcome", "upstream")} == {
        "call": 1,
        "tool": "read_file",
        "role": "viewer",
        "outcome": "ok",
        "upstream": "drive",
    }
    assert {k: http[k] for k in ("method", "route", "status", "outcome")} == {
        "method": "POST",
        "route": "/mcp",
        "status": 200,
        "outcome": "ok",
    }
    for line in (tool, http):
        assert isinstance(line["duration_ms"], int) and line["duration_ms"] >= 0
        assert isinstance(line["store_ops"], int) and line["store_ops"] >= 1
    # The request did everything the call did, and the bearer and rate-limit checks too.
    assert http["store_ops"] > tool["store_ops"]


@pytest.mark.parametrize(
    ("role", "tool", "arguments", "outcome"),
    [
        ("viewer", "read_file", {"file_id": "notes-txt"}, "ok"),
        ("viewer", "trash_file", {"file_id": "notes-txt"}, "refused_role"),
        ("viewer", "read_file", {"file_id": "outside-file"}, "refused_allowlist"),
        ("viewer", "search_files", {"query": "q" * 201}, "invalid_input"),
        ("viewer", "read_file", {}, "invalid_input"),
    ],
)
def test_outcome_classes(c, capsys, role, tool, arguments, outcome) -> None:
    capsys.readouterr()
    call(c, tool, role, **arguments)
    (line,) = metric(read_lines(capsys), "tool_metric")
    assert line["outcome"] == outcome and line["outcome"] in obs.TOOL_OUTCOMES
    assert line["tool"] == tool


def test_an_unexpected_failure_is_an_error_with_its_class_only(c, capsys, monkeypatch) -> None:
    from tests.conftest import FakeDrive

    def boom(self, *args, **kwargs):
        raise KeyError(f"{FILE_NAME} for {OTHER_EMAIL}")

    monkeypatch.setattr(FakeDrive, "list_files", boom)
    capsys.readouterr()
    call(c, "search_files", query=QUERY)
    lines = read_lines(capsys)
    (line,) = metric(lines, "tool_metric")
    assert line["outcome"] == "error" and line["error_class"] == "KeyError"
    text = json.dumps([row for row in lines if row["event"] in METRIC_EVENTS])
    assert "zebra" not in text and "wombat" not in text


def test_an_upstream_failure_is_classed_as_upstream(c, capsys, monkeypatch) -> None:
    from google.auth.exceptions import RefreshError

    from tests.conftest import FakeDrive

    def busy(self, *args, **kwargs):
        raise RefreshError("Internal Error", retryable=True)

    monkeypatch.setattr(FakeDrive, "list_files", busy)
    capsys.readouterr()
    call(c, "search_files", query="x")
    (line,) = metric(read_lines(capsys), "tool_metric")
    assert line["outcome"] == "upstream_error" and "error_class" not in line


def test_every_known_refusal_code_has_an_outcome_class() -> None:
    for code in (
        "permission_denied",
        "forbidden",
        "role_scope",
        "access_required",
        "onedrive_not_allowed",
        "twitter_not_allowed",
        "invalid_input",
        "not_connected",
        "notion_not_connected",
        "onedrive_reconnect",
        "twitter_rate_limited",
        "upstream_error",
        "notion_unavailable",
        "internal_error",
        "something_new",
        None,
        17,
    ):
        assert obs.outcome_for_code(code) in obs.TOOL_OUTCOMES


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (200, "ok"),
        (303, "ok"),
        (400, "client_error"),
        (401, "unauthenticated"),
        (404, "client_error"),
        (429, "rate_limited"),
        (500, "error"),
        (503, "error"),
        (None, "exception"),
    ],
)
def test_http_outcome_classes(status, outcome) -> None:
    assert obs.http_outcome(status) == outcome and outcome in obs.HTTP_OUTCOMES


# ---- nothing personal ----


def test_no_file_name_address_query_or_token_reaches_a_metric_line(c, capsys) -> None:
    capsys.readouterr()
    hostile_tool = f"read_{OTHER_EMAIL}"
    call(c, "read_file", file_id=FILE_ID)
    call(c, "search_files", query=QUERY)
    call(c, "get_metadata", file_id=FILE_ID)
    call(c, "read_file", file_id="outside-file")
    call(c, hostile_tool, file_id=FILE_ID)
    c.get(f"/login?next=/files&q={QUERY}&email={OTHER_EMAIL}")
    c.get(f"/files/{FILE_ID}/{FILE_NAME}?who={OTHER_EMAIL}")
    c.get(f"/{OTHER_EMAIL}")
    c.post("/mcp", json={}, headers={"Authorization": "Bearer made-up-token-zebra"})
    c.get("/health", headers={"User-Agent": f"zebra/{OTHER_EMAIL}", "Referer": f"/{FILE_NAME}"})
    lines = read_lines(capsys)
    metrics = [line for line in lines if line["event"] in METRIC_EVENTS]
    assert len(metric(metrics, "tool_metric")) == 5 and len(metric(metrics, "http_request")) == 10
    text = json.dumps(metrics)
    for secret in (
        FILE_NAME,
        FILE_ID,
        QUERY,
        "zebra",
        "quokka",
        "wombat",
        OTHER_EMAIL,
        OWNER_EMAIL,
        OWNER_EMAIL.split("@")[0] + "@",
        "outside-file",
        TOKENS["viewer"],
        "viewer-tok",
    ):
        assert secret not in text, secret
    # No account tag either: a metric line cannot be tied to a person without its audit line.
    assert all("actor" not in line and "token_name" not in line for line in metrics)
    # The tool nobody registered is "unknown", and every route is a template from the table.
    assert {line["tool"] for line in metric(metrics, "tool_metric")} == {
        "read_file",
        "search_files",
        "get_metadata",
        "unknown",
    }
    for line in metric(metrics, "http_request"):
        assert line["route"] in {"/mcp", "/login", "/health", "/{path:path}", "unmatched"} or (
            "{" in line["route"]
        ), line["route"]


def test_every_field_value_is_from_a_small_fixed_set(c, capsys) -> None:
    capsys.readouterr()
    for _ in range(3):
        call(c, "read_file", file_id=FILE_ID)
        c.get(f"/no/such/{FILE_NAME}")
    c.request("BREW", "/health")
    lines = [line for line in read_lines(capsys) if line["event"] in METRIC_EVENTS]
    for line in lines:
        for key, value in line.items():
            assert isinstance(value, (str, int)) and not isinstance(value, bool), (key, value)
            if isinstance(value, str):
                assert len(value) <= 120 and "\n" not in value
    assert {line["method"] for line in metric(lines, "http_request")} <= {"GET", "POST", "OTHER"}
    assert {line["outcome"] for line in lines if "outcome" in line} <= set(
        obs.TOOL_OUTCOMES + obs.HTTP_OUTCOMES
    )
    assert len({line["route"] for line in metric(lines, "http_request")}) <= 4


def test_route_is_the_template_not_the_path(c, capsys) -> None:
    capsys.readouterr()
    c.get("/requests/abc123secret")
    c.get("/mcp/role/my-private-role-name")
    routes = [line["route"] for line in metric(read_lines(capsys), "http_request")]
    assert routes == ["/requests/{rid}", "/mcp/role/{agent_role}"]


# ---- upstream timing and store round-trips ----


def test_upstream_calls_are_timed_and_named_from_a_fixed_set() -> None:
    record = obs.RequestRecord("a" * 32)
    token = obs._current.set(record)
    try:
        with obs.upstream_call("drive"):
            pass
        with obs.upstream_call("drive"):
            pass
        assert (record.upstream, record.upstream_calls) == ("drive", 2)
        with obs.upstream_call("api.notion.com"):
            pass
        assert record.upstream == "mixed" and record.upstream_calls == 3
    finally:
        obs._current.reset(token)
    # A host that is not one of ours is never written down.
    assert obs.upstream_call("evil.example.com").service == "other"
    assert obs.upstream_call("GRAPH.microsoft.com").service == "onedrive"
    # Outside a request nothing is recorded and nothing fails.
    with obs.upstream_call("drive"):
        pass
    obs.note_store_op()


def test_an_upstream_call_that_raises_is_still_timed_and_still_raises() -> None:
    record = obs.RequestRecord("a" * 32)
    token = obs._current.set(record)
    try:
        with pytest.raises(TimeoutError), obs.upstream_call("drive"):
            raise TimeoutError
        assert record.upstream_calls == 1
    finally:
        obs._current.reset(token)


def test_emit_never_raises(monkeypatch) -> None:
    class Closed:
        def write(self, text: str) -> None:
            raise OSError("stdout is gone")

        def flush(self) -> None:
            raise OSError("stdout is gone")

    monkeypatch.setattr(obs.sys, "stdout", Closed())
    obs.emit("http_request", status=200)
