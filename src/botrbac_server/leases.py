"""What plans (bridge/plans.py) and tasks (tasks.py) share: which work can start, a lease on
the work somebody took. Plain functions on plain records: who may do what is the caller's
business, and both save with `store.change`, which never loses a change made at the same
moment.

A lease is a time, `lease_until`, in the record. Nothing runs when it passes: every reader
works out from the clock that it has ended (`ended`), so it holds on a server without a
worker, and after a restart.
"""

import secrets
from collections.abc import Container, Iterable
from typing import Any

LEASE_MINUTES = 30
LEASE_LEAST = 5
LEASE_MOST = 24 * 60
# The holder is told this long before its lease ends.
WARN_SECONDS = 5 * 60


def new_claim() -> str:
    """What the holder has to send with every change: new each time work is taken, so what
    is left over from an earlier time does not fit."""
    return secrets.token_urlsafe(18)


def lease_end(now: float, minutes: int) -> float:
    return now + min(max(minutes, LEASE_LEAST), LEASE_MOST) * 60


def _until(item: dict[str, Any]) -> float | None:
    until = item.get("lease_until")
    if isinstance(until, (int, float)) and not isinstance(until, bool):
        return float(until)
    return None


def ended(item: dict[str, Any], now: float) -> bool:
    """Whether the lease on `item` has run out. Work without one never runs out."""
    until = _until(item)
    return until is not None and until <= now


def ending(item: dict[str, Any], now: float) -> bool:
    """Whether the lease still runs and is about to end."""
    until = _until(item)
    return until is not None and now < until <= now + WARN_SECONDS


def can_start(
    items: Iterable[dict[str, Any]], needs: str, finished: Container[object]
) -> list[dict[str, Any]]:
    """The waiting items for which everything they come after (their `needs` field) is
    finished."""
    return [
        item
        for item in items
        if item["state"] == "waiting" and all(one in finished for one in item[needs])
    ]
