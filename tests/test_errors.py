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
