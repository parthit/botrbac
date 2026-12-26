"""`errors.report_exception`: the one place unexpected errors go.

The sink is somebody else's code (an error tracker); it must get the exception, and must never
turn a reported error into a second one.
"""

import logging

import pytest

from scoped_drive_mcp import errors


def _boom() -> ValueError:
    try:
        raise ValueError("the original failure")
    except ValueError as exc:
        return exc


def test_without_a_sink_the_error_is_only_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(errors, "sink", None)
    with caplog.at_level(logging.ERROR, logger=errors.__name__):
        errors.report_exception(_boom(), where="tool read_file")
    assert [r.getMessage() for r in caplog.records] == ["unhandled error in tool read_file"]


def test_the_sink_gets_the_exception_and_where_it_happened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[BaseException, str]] = []
    monkeypatch.setattr(errors, "sink", lambda exc, where: seen.append((exc, where)))
    exc = _boom()
    errors.report_exception(exc, where="dashboard /files")
    assert seen == [(exc, "dashboard /files")]


def test_a_failing_sink_is_logged_and_never_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(exc: BaseException, where: str) -> None:
        raise RuntimeError("tracker is down")

    monkeypatch.setattr(errors, "sink", broken)
    with caplog.at_level(logging.WARNING, logger=errors.__name__):
        errors.report_exception(_boom(), where="webhook")  # must not raise
    messages = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert messages == [
        ("ERROR", "unhandled error in webhook"),
        ("WARNING", "error sink failed in webhook"),
    ]
    # The sink's own failure is not passed on to whatever the tracker might log.
    assert "tracker is down" not in caplog.records[1].getMessage()


def test_the_sink_is_read_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """`errors.sink = ...` after import must take effect (that is how it is wired up)."""
    calls: list[str] = []
    monkeypatch.setattr(errors, "sink", None)
    errors.report_exception(_boom(), where="before")
    monkeypatch.setattr(errors, "sink", lambda exc, where: calls.append(where))
    errors.report_exception(_boom(), where="after")
    assert calls == ["after"]


def test_an_ended_drive_connection_is_a_warning_not_an_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Google ending a connection is expected and every caller asks for a reconnect, so it
    must not be reported as "unhandled error" or reach the error tracker."""
    from google.auth.exceptions import RefreshError

    seen: list[str] = []
    monkeypatch.setattr(errors, "sink", lambda exc, where: seen.append(where))
    with caplog.at_level(logging.WARNING, logger=errors.__name__):
        errors.report_exception(
            RefreshError("invalid_grant: Token has been expired or revoked."), where="browse"
        )
        # Google's token service being busy is still an error worth a traceback.
        errors.report_exception(RefreshError("Internal Error", retryable=True), where="browse")
    assert [(r.levelname, r.getMessage(), bool(r.exc_info)) for r in caplog.records] == [
        (
            "WARNING",
            "Google ended a Drive connection (seen in browse): its owner reconnects",
            False,
        ),
        ("ERROR", "unhandled error in browse", True),
    ]
    assert seen == ["browse"]
