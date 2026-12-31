"""What the rest of the server needs to know about events: how one is reported, and how a part
of the server says what has come due. The design: docs/design/handoffs-and-events.md."""

from typing import Protocol

# Every assistant of the person that may receive the event, and not one of them.
EVERYONE = "*"
# The event of a message in the mailbox.
MAIL = "mail.received"


class Emit(Protocol):
    """Reports that something happened. Call it after the change itself is stored."""

    def __call__(
        self,
        email: str,
        name: str,
        id: str,
        *,
        to: str,
        once: str,
        mail: str = "",
        with_person: bool = False,
    ) -> None:
        """`email` is whose log it goes in, `name` the event, `id` what the assistant hands to
        an ordinary tool. `to` is the grant id of one assistant, or EVERYONE. `once` names the
        happening: the same person, name and `once` again adds nothing. `mail` is the message
        that says the same, if there is one, so that only one of the two wakes its reader.
        `with_person`: it is about a list shared with another person, so it is only delivered
        while the assistant's Handoffs switch is on. It never raises: the change it reports
        has already been made. It reads and writes the store, so call it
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
