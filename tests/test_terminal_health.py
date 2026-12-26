"""The Terminals page never vouches for a computer it has not heard from."""

from types import SimpleNamespace
from typing import Any

from scoped_drive_mcp.rendering import _env


def _health(**fields: Any) -> str:
    computer = {
        "id": "t1",
        "coverage": None,
        "hook_missing": None,
        "unguarded": None,
        "key_registered": None,
        "last_seen": None,
    } | fields
    macro = _env.get_template("_terminal_health.html").module.terminal_health  # type: ignore[attr-defined]
    return str(macro(SimpleNamespace(**computer), None, lambda _cov: [], str))


def test_a_computer_that_never_reported_is_not_called_protected() -> None:
    page = _health()
    assert "Not checked yet" in page and "Protected" not in page


def test_a_computer_that_reported_no_problem_is_protected() -> None:
    page = _health(last_seen=1_700_000_000.0, coverage={"agents_detected": ["claude-code"]})
    assert "Protected" in page and "Not checked yet" not in page
