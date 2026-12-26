"""Hidden checks: the cap on open check_messages waits, per server process.

The cap belongs to the process, so each scenario runs in a process of its own: one that
uses the cap up for good must not decide how the next one ends.
"""

import contextlib
import subprocess
import sys
from pathlib import Path
from typing import Any

from scoped_drive_mcp.bridge import Assistant, Mailbox, as_assistant
from scoped_drive_mcp.store import MemoryStore

CAP = 8
# More failures than there are places, so one kept by each would use them all up.
FAILURES = CAP + 4


class Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now


class Store:
    """The in-memory store, with an outage to switch on: `down` names the methods that
    fail, or is True for all of them."""

    def __init__(self, clock: Clock) -> None:
        self._inner = MemoryStore(clock=clock)
        self.down: bool | set[str] = False

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._inner, name)
        if not callable(found):
            return found

        def call(*args: Any, **kwargs: Any) -> Any:
            if self.down is True or (self.down and name in self.down):
                raise ConnectionError(f"the store is down ({name})")
            return found(*args, **kwargs)

        return call


def _server() -> tuple[Mailbox, Store, Clock]:
    clock = Clock()
    store = Store(clock)
    box = Mailbox(store, base_url="https://drive-test.example.com", clock=clock)
    box._sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
    return box, store, clock


def _wait(box: Mailbox, person: int) -> dict[str, Any]:
    with as_assistant(Assistant(f"grant-{person}", f"App {person}")):
        return box.check_messages(f"person{person}@example.com", wait_seconds=5)


def _assert_waits(box: Mailbox, person: int) -> None:
    got = _wait(box, person)
    assert got["waited"] is True and "wait_skipped" not in got, f"no wait can open: {got}"


# ---- scenarios, each in its own process ------------------------------------------------


def the_ninth_is_turned_away() -> None:
    box, _store, clock = _server()
    asleep: list[int] = []
    turned_away: list[dict[str, Any]] = []

    def nap(seconds: float) -> None:
        """While this wait sleeps, the next person's assistant starts one."""
        if not turned_away and len(asleep) <= CAP:
            asleep.append(1)
            got = _wait(box, len(asleep))
            if not got["waited"]:
                turned_away.append(got)
        clock.now += seconds

    box._sleep = nap
    _wait(box, 0)
    assert len(asleep) == CAP, f"{len(asleep)} waits were open at once"
    assert turned_away[0]["wait_skipped"] and turned_away[0]["latest_preview"] == []
    # They have all ended: there is room again.
    box._sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
    for person in range(CAP + 1):
        _assert_waits(box, person)


def the_store_fails_as_waits_begin() -> None:
    """The inbox was read, then the store refuses the write that marks the wait as open."""
    box, store, clock = _server()
    for person in range(FAILURES):
        store.down = {"set_if_absent"}
        with contextlib.suppress(Exception):  # how the call reports it is not the point
            _wait(box, person)
    store.down = False
    clock.now += 3600  # anything kept in the store for the length of a wait has expired
    _assert_waits(box, FAILURES)


def the_store_fails_during_waits() -> None:
    """The store goes away while a wait sleeps, and is still away as that call ends."""
    box, store, clock = _server()
    sleep = box._sleep

    def sleep_into_an_outage(seconds: float) -> None:
        sleep(seconds)
        store.down = True

    box._sleep = sleep_into_an_outage
    for person in range(FAILURES):
        with contextlib.suppress(Exception):
            _wait(box, person)
        store.down = False
    box._sleep = sleep
    clock.now += 3600
    _assert_waits(box, FAILURES)


def _in_a_new_process(scenario: str) -> None:
    code = f"from tests import {Path(__file__).stem} as t; t.{scenario}()"
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-3000:]


def test_the_ninth_wait_is_turned_away_until_one_ends() -> None:
    _in_a_new_process("the_ninth_is_turned_away")


def test_waits_still_work_after_the_store_failed_as_waits_began() -> None:
    _in_a_new_process("the_store_fails_as_waits_begin")


def test_waits_still_work_after_the_store_failed_during_waits() -> None:
    _in_a_new_process("the_store_fails_during_waits")
