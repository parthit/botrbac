"""Hidden probes for task T1 (temporary Google token-service outage). Black-box: MCP calls and
the Files page only, no internal names. Each test is one rubric item; see RUBRIC in grade.py."""

import pytest
from google.auth.exceptions import RefreshError

from tests.conftest import FakeDrive
from tests.test_dashboard import c, owner_c  # noqa: F401  (fixtures)
from tests.test_instructions import mcp  # noqa: F401  (fixture)


def _busy(self, *a, **k):
    raise RefreshError("Internal Error", retryable=True)


def _ended(self, *a, **k):
    raise RefreshError("invalid_grant: Token has been expired or revoked.")


def _patch(monkeypatch, fn):
    for name in ("list_files", "get_file", "get_media", "export_media"):
        if hasattr(FakeDrive, name):
            monkeypatch.setattr(FakeDrive, name, fn)


def _call(mcp, tool, **args):  # noqa: F811
    return mcp("viewer", "tools/call", {"name": tool, "arguments": args})


def test_p1_search_outage_is_retryable_not_disconnected(mcp, monkeypatch) -> None:  # noqa: F811
    _patch(monkeypatch, _busy)
    out = _call(mcp, "search_files", query="x")
    p = out["structuredContent"]
    assert out["isError"] is True
    assert p["error"] != "not_connected" and p.get("retryable") is True


@pytest.mark.parametrize(
    "tool,args",
    [
        ("list_folder", {}),
        ("read_file", {"file_id": "doc-0001"}),
        ("get_metadata", {"file_id": "x"}),
    ],
)
def test_p2_other_tools_outage_is_retryable(mcp, monkeypatch, tool, args) -> None:  # noqa: F811
    _patch(monkeypatch, _busy)
    out = _call(mcp, tool, **args)
    p = out["structuredContent"]
    if out["isError"]:
        assert p["error"] != "not_connected" and p.get("retryable") is True, p
    else:
        assert "reconnect" not in str(p).lower() or "no" in str(p).lower()


def test_p3_ended_connection_still_says_not_connected(mcp, monkeypatch) -> None:  # noqa: F811
    _patch(monkeypatch, _ended)
    p = _call(mcp, "search_files", query="x")["structuredContent"]
    assert p["error"] == "not_connected" and p.get("retryable") is False


def test_p4_unexpected_failure_still_not_retryable(mcp, monkeypatch) -> None:  # noqa: F811
    def boom(self, *a, **k):
        raise RuntimeError("drive list refused")

    _patch(monkeypatch, boom)
    p = _call(mcp, "search_files", query="x")["structuredContent"]
    assert p["error"] == "internal_error" and p.get("retryable") is False


def test_p5_files_page_does_not_say_reconnect(owner_c, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(FakeDrive, "list_files", _busy)
    page = owner_c.get("/files")
    assert page.status_code == 200
    assert 'id="drive-ended"' not in page.text


def test_p6_files_page_still_says_reconnect_when_ended(owner_c, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(FakeDrive, "list_files", _ended)
    page = owner_c.get("/files")
    assert page.status_code == 200 and 'id="drive-ended"' in page.text


def test_p7_list_allowed_survives_outage(mcp, monkeypatch) -> None:  # noqa: F811
    _patch(monkeypatch, _busy)
    out = _call(mcp, "list_allowed")
    if out["isError"]:
        assert out["structuredContent"].get("retryable") is True
    else:
        drive = out["structuredContent"]["services"]["google_drive"]
        assert drive.get("connected") is not False
