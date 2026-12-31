"""What the rest of the server needs to know about events: how one is reported, and how a part
of the server says what has come due. The design: docs/design/handoffs-and-events.md."""

from typing import Protocol

# Every assistant of the person that may receive the event, and not one of them.
EVERYONE = "*"


class Emit(Protocol):
    """Reports that something happened. Call it after the change itself is stored."""

    def __call__(self, email: str, name: str, id: str, *, to: str, once: str) -> None:
        """`email` is whose log it goes in, `name` the event, `id` what the assistant hands to
        an ordinary tool. `to` is the grant id of one assistant, or EVERYONE. `once` names the
        happening: the same person, name and `once` again adds nothing. It never raises: the
        change it reports has already been made. It reads and writes the store, so call it
        from a thread, never on the event loop."""


class Due(Protocol):
    """A part of the server with things that fall due: clocks, monitors, leases, handoffs."""

    # The events it can cause. A poll for one of them runs this part first.
    events: frozenset[str]

    def run(self, email: str, now: float, *, grant: str | None, deadline: float) -> bool:
        """Does what is due for one person, and says whether anything is left to wait for: False
        lets the tick forget this person. `grant` limits it to one assistant's things (a poll), None
        does all of them (the tick). It stops at `deadline`, in the same clock as `now`. Each
        thing is claimed in the store before it is done, so running twice does it once."""
