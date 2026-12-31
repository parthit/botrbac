"""Each run says what it saw. `scripts/journeys` prints that, one line a run."""

import re
from collections.abc import Callable, Iterator

import pytest

from tests.journeys.world import World, world


@pytest.fixture
def saw(request: pytest.FixtureRequest) -> Callable[[str], None]:
    """Write down what a run saw, for the line it gets at the end."""
    return lambda text: request.node.user_properties.append(("saw", text))


@pytest.fixture
def w() -> Iterator[World]:
    with world() as made:
        yield made


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    ran = [
        (int(number[1]), outcome, report)
        for outcome in ("passed", "failed", "skipped")
        for report in terminalreporter.stats.get(outcome, [])
        if (number := re.search(r"::test_run_(\d+)_", report.nodeid))
        and (report.when == "call" or outcome != "passed")
    ]
    if not ran:
        return
    terminalreporter.section("runs")
    for _, outcome, report in sorted(ran, key=lambda row: (row[0], row[2].nodeid)):
        name = re.sub(r".*::test_run_(\d+)_", r"\1. ", report.nodeid).replace("_", " ")
        told = "; ".join(text for key, text in report.user_properties if key == "saw")
        terminalreporter.write_line(f"{outcome:<7} {report.duration:5.1f}s  {name}: {told}")
