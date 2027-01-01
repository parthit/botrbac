"""What happened, one short list per person, and who may hear of it.

A row is `[event id, name, id, for whom, when, message]`: ids and a time, never a name, a title, an
address or text. What an id stands for is read with an ordinary tool, which checks access
again, so nothing here lets anyone read anything.

`EventLog.emit` is the server's `Emit` (events/__init__.py). A cursor says where a listener
is in the list. It is encrypted, so it tells its holder nothing, and it only works for the
assistant, event and arguments it was made for.
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import InvalidToken

from ..audit import app_tag
from ..auth import Principal
from ..errors import report_exception
from ..policy import may_call
from ..store import KeyValueStore, purpose_fernet
from ..store.protocol import log_row
from . import EVERYONE

logger = logging.getLogger(__name__)

LOG_KEY = "events:log"
ONCE_KEY = "events:once:"
SEEN_KEY = "events:seen"

KEEP = 1000
KEEP_FOR = 7 * 24 * 3600
# Longer than a row is kept, so a row never comes back while a cursor could still see both.
ONCE_FOR = 8 * 24 * 3600
# What a poll reads first. A cursor made lately is always this near the head.
HEAD = 100

# A person was asked for something. Never delivered: it only makes the asking assistant's
# next polls come sooner, since the answer is often a tap away.
ASKED = "access.asked"
ASKED_FOR = 15 * 60
_DECIDED = ("access.approved", "access.denied")

POLL_WAITING_MS = 3_000
POLL_BUSY_MS = 5_000
POLL_QUIET_MS = 30_000
_BUSY_FOR = 120
# A poll notes that someone is listening at most this often.
SEEN_EVERY = 120

# What an id in an event may look like. Anything else could be a name or text.
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
# Later than any real event (the year 5138), and still a time `datetime` can show.
LAST_TIME = 1e11


@dataclass(frozen=True)
class Kind:
    """One event an assistant can hear of, and the tool that reads what its id names."""

    tool: str
    title: str
    description: str
    id: str  # what the id is, for the payload's schema
    # Whether it can be for an API token. The others only ever go to a connected app.
    token: bool = False
    # What the assistant must be able to do about it, besides reading it.
    acts: str = ""


EVENTS: dict[str, Kind] = {
    "access.approved": Kind(
        "check_access_request",
        "Access approved",
        "Your human approved an access request you filed. Retry the call that was refused.",
        "The request_id to pass to check_access_request",
        token=True,
    ),
    "access.denied": Kind(
        "check_access_request",
        "Access denied",
        "Your human denied an access request you filed. Do not retry the call.",
        "The request_id to pass to check_access_request",
        token=True,
    ),
    "mail.received": Kind(
        "get_thread",
        "Message received",
        "Another of your human's assistants sent you a message.",
        "The msg_id of the message; get_thread reads it",
    ),
    "plan.your_turn": Kind(
        "get_plan",
        "Your turn in a plan",
        "A step of yours in a shared plan is ready to start.",
        "The plan_id to pass to get_plan",
    ),
    "plan.finished": Kind(
        "get_plan",
        "Plan finished",
        "A plan you share is done, or was cancelled.",
        "The plan_id to pass to get_plan",
    ),
    "task.available": Kind(
        "find_tasks",
        "Task available",
        "A task you may claim is open.",
        "The task_id to pass to find_tasks",
        acts="claim_task",
    ),
    "task.lease_ending": Kind(
        "find_tasks",
        "Task time running out",
        "Your hold on a task ends in a few minutes. Renew it if you are still working on it.",
        "The task_id to pass to find_tasks",
    ),
    "task.finished": Kind(
        "find_tasks",
        "Task finished",
        "A task you created is done, failed or was cancelled.",
        "The task_id to pass to find_tasks",
    ),
    "handoff.offered": Kind(
        "get_handoff",
        "Handoff offered",
        "Work was handed to you.",
        "The handoff_id to pass to get_handoff",
    ),
    "handoff.accepted": Kind(
        "get_handoff",
        "Handoff accepted",
        "Work you handed over was accepted.",
        "The handoff_id to pass to get_handoff",
    ),
    "handoff.message": Kind(
        "get_handoff",
        "Handoff message",
        "The other side wrote to you about a handoff, or its person changed it.",
        "The handoff_id to pass to get_handoff",
    ),
    "handoff.returned": Kind(
        "get_handoff",
        "Handoff returned",
        "Work you handed over came back with its result.",
        "The handoff_id to pass to get_handoff",
    ),
    "handoff.ended": Kind(
        "get_handoff",
        "Handoff ended",
        "A handoff you are part of ended.",
        "The handoff_id to pass to get_handoff",
    ),
    "clock.due": Kind(
        "list_alarms",
        "Alarm due",
        "An alarm you set is due.",
        "The id of the alarm in list_alarms",
    ),
    "file.changed": Kind(
        "list_watches",
        "File changed",
        "A file or page you watch changed.",
        "The id of the watch in list_watches",
    ),
    "message.arrived": Kind(
        "list_watches",
        "Mail arrived",
        "New mail arrived where you watch for it.",
        "The id of the watch in list_watches",
    ),
}


def token_tag(token_name: str) -> str:
    """The name of an API token's own rows. A connected app's are under `app_tag`."""
    return "t" + hashlib.sha256(f"token\x00{token_name}".encode()).hexdigest()[:12]


def listener_tag(principal: Principal) -> str:
    """Whose rows this caller may see, besides those for everyone."""
    if principal.grant_id:
        return app_tag(principal.grant_id)
    return token_tag(principal.token_name)


def _with_person(tag: str) -> str:
    """Whose a row is that only counts while the assistant may take part in handoffs."""
    return f"{tag}+person"


def may_receive(principal: Principal | None, name: str) -> bool:
    """Whether this caller may hear of this event at all: it may use the tool that reads it,
    and the one that does something about it if there is one.
    Whether that tool exists on this server is asked of the server (`offered`)."""
    kind = EVENTS.get(name)
    if kind is None or principal is None or (principal.grant_id is None and not kind.token):
        return False
    return may_call(principal, kind.tool) and (not kind.acts or may_call(principal, kind.acts))


@dataclass(frozen=True)
class Row:
    event_id: str
    name: str
    id: str
    to: str
    at: float
    # The message that said the same, or "". Whichever came first woke its reader.
    mail: str = ""

    def shown(self) -> dict[str, Any]:
        """The event as it leaves this server. Nothing else is ever in it."""
        at = datetime.fromtimestamp(self.at, UTC).isoformat(timespec="milliseconds")
        when = at.replace("+00:00", "Z")
        return {
            "eventId": self.event_id,
            "name": self.name,
            "timestamp": when,
            "data": {"type": self.name, "id": self.id, "at": when},
        }


@dataclass(frozen=True)
class Place:
    """Where a listener is: after the event `last` ("" when there was none)."""

    last: str
    made: float
    # When this listener was last written down as listening (`events:seen`).
    seen: float = 0.0


@dataclass(frozen=True)
class Batch:
    events: list[Row]
    last: str
    truncated: bool
    more: bool
    next_poll_ms: int
    # The place just before the first of `events`, or the newest row without any.
    start: str
    # How many rows were after the place asked for, whoever they were for.
    passed: int = 0


class BadCursorError(ValueError):
    """Not a cursor of ours, or made for another listener, event or arguments."""


def canonical(arguments: dict[str, Any] | None) -> str:
    return json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"))


def _parse(raw: str) -> Row | None:
    """One stored row, or None for anything `add` would not have written: the log is not
    signed, and its id reaches an assistant."""
    try:
        row: Any = json.loads(raw)
        event_id, name, ident, to, at, mail = row
        if not all(isinstance(one, str) for one in (event_id, name, ident, to, mail)):
            return None
        ids = _ID.fullmatch(event_id) and _ID.fullmatch(ident) and _ID.fullmatch(mail or ident)
        if not ids or not to or (name not in EVENTS and name != ASKED):
            return None
        at = float(at)
        return Row(event_id, name, ident, to, at, mail) if 0 <= at < LAST_TIME else None
    except (ValueError, TypeError, OverflowError):
        return None


class EventLog:
    def __init__(
        self,
        store_for: Callable[[str], KeyValueStore],
        key: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store_for = store_for
        self.clock = clock
        # Without a key of the server's, cursors and event ids hold for this process only.
        key = key or secrets.token_urlsafe(32)
        self._fernet = purpose_fernet(key, "event cursor")
        self._id_key = hmac.new(key.strip().encode(), b"botrbac event id v1", hashlib.sha256)
        # Told (email, event name, whose) after a new row, to send webhooks.
        self.on_event: Callable[[str, str, str], None] | None = None

    # --- writing ---------------------------------------------------------------------------

    def emit(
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
        """`Emit` in events/__init__.py."""
        tag = to if to == EVERYONE else app_tag(to)
        self.add(email, name, id, tag=tag, once=once, mail=mail, with_person=with_person)

    def add(
        self,
        email: str,
        name: str,
        id: str,
        *,
        tag: str,
        once: str,
        mail: str = "",
        with_person: bool = False,
    ) -> None:
        """`emit` for a caller that knows the assistant by its tag. Never raises."""
        try:
            if name not in EVENTS and name != ASKED:
                raise ValueError("unknown event")
            if not email or not tag or not all(map(_ID.fullmatch, (id, mail or id))):
                raise ValueError("an event needs a person, a receiver and an id")
            to = _with_person(tag) if with_person else tag
            if self._write(email, name, id, to, once, mail) and self.on_event and name != ASKED:
                self.on_event(email, name, tag)
        except Exception as exc:  # noqa: BLE001 - what it reports has already been saved
            report_exception(exc, where=f"event:{name}")

    def _write(self, email: str, name: str, ident: str, tag: str, once: str, mail: str) -> bool:
        digest = self._id_key.copy()
        digest.update(json.dumps([email, name, once]).encode())
        event_id = digest.hexdigest()[:32]
        row = json.dumps([event_id, name, ident, tag, round(self.clock(), 3), mail])
        mark = (f"{ONCE_KEY}{event_id}", ONCE_FOR)
        return log_row(self.store_for(email), LOG_KEY, row, KEEP, once=mark) == "kept"

    # --- reading ---------------------------------------------------------------------------

    def _rows(self, email: str, end: int) -> list[Row]:
        raws = self.store_for(email).lrange(LOG_KEY, 0, end)
        return [row for row in map(_parse, raws) if row is not None]

    def read(
        self,
        email: str,
        name: str,
        tag: str,
        place: Place | None,
        *,
        max_age: float | None = None,
        limit: int = 50,
        with_person: bool = False,
    ) -> Batch:
        """The rows of one event for one listener after `place`, oldest first. None is "from
        now". One read of the list, unless the place is far back in it. `with_person`: also
        those about work shared with another person, which only an assistant that takes part
        in handoffs now may hear of."""
        mine_too = {tag, EVERYONE, *([_with_person(tag)] if with_person else [])}
        now = self.clock()
        rows = self._rows(email, HEAD - 1)
        head = rows[0].event_id if rows else ""
        pace = _pace(rows, name, tag, now)
        if place is None:
            return Batch([], head, False, False, pace, head)
        lost = now - place.made > KEEP_FOR
        after = None if lost else _after(rows, place.last)
        if after is None and not lost and len(rows) >= HEAD:
            rows = self._rows(email, KEEP - 1)
            after = _after(rows, place.last)
        if after is None and not lost and place.last == "" and len(rows) < KEEP:
            after = rows  # the list was empty then, and nothing has left it since
        if after is None:
            return Batch([], head, True, False, pace, head)
        mine = [r for r in reversed(after) if r.name == name and r.to in mine_too]
        oldest = now - (KEEP_FOR if max_age is None else min(max_age, KEEP_FOR))
        fresh = [r for r in mine if r.at >= oldest]
        start = head
        if fresh:
            at = rows.index(fresh[0]) + 1
            start = rows[at].event_id if at < len(rows) else place.last
        more = len(fresh) > limit
        fresh = fresh[:limit]
        return Batch(
            fresh,
            fresh[-1].event_id if more else head,
            len(mine) > 0 and mine[0].at < oldest,
            more,
            pace,
            start,
            passed=len(after),
        )

    # --- cursors ---------------------------------------------------------------------------

    def cursor(self, email: str, tag: str, name: str, arguments: str, place: Place) -> str:
        body = [email, tag, name, arguments, place.last, place.made, place.seen]
        return str(self._fernet.encrypt(json.dumps(body).encode()).decode())

    def place(self, email: str, tag: str, name: str, arguments: str, cursor: str) -> Place:
        """The place a cursor names. Raises BadCursorError."""
        try:
            body: Any = json.loads(self._fernet.decrypt(cursor.encode()))
            *whose, last, made, seen = body
            place = Place(str(last), float(made), float(seen))
        except (InvalidToken, ValueError, TypeError):
            raise BadCursorError from None
        if whose != [email, tag, name, arguments]:
            raise BadCursorError
        return place

    # --- who is listening ------------------------------------------------------------------

    def note_listening(self, email: str, tag: str, name: str) -> None:
        self.store_for(email).hset(SEEN_KEY, f"{tag}|{name}", str(int(self.clock())))

    def last_listened(self, email: str, tag: str, name: str) -> float:
        return _number(self.store_for(email).hget(SEEN_KEY, f"{tag}|{name}"))

    def note_address(self, email: str, tag: str, name: str, until: float) -> None:
        """A web address hears of `name` until then, unless it is asked for again."""
        self.store_for(email).hset(SEEN_KEY, f"{tag}|{name}|web", str(int(until)))

    def heard_from(self, email: str) -> list[tuple[str, str, float]]:
        """Who polls for what: (tag, event name, when it last asked)."""
        rows = self.store_for(email).hgetall(SEEN_KEY).items()
        polls = [(*key.partition("|")[::2], _number(at)) for key, at in rows]
        # Not `note_address`, nor a wake-up held back (due.py).
        return [(tag, name, at) for tag, name, at in polls if name in EVENTS]

    def forget_listener(self, email: str, tag: str) -> None:
        """An assistant was disconnected."""
        store = self.store_for(email)
        for field in store.hgetall(SEEN_KEY):
            if field.startswith(f"{tag}|"):
                store.hdel(SEEN_KEY, field)


def _number(raw: str | None) -> float:
    try:
        return float(raw or 0)
    except ValueError:
        return 0.0


def _after(rows: list[Row], last: str) -> list[Row] | None:
    """The rows newer than `last`, newest first, or None when it is not among them."""
    for at, row in enumerate(rows):
        if row.event_id == last:
            return rows[:at]
    return None


def _pace(rows: list[Row], name: str, tag: str, now: float) -> int:
    """When to look again: soon while a person is about to answer, or things are moving."""
    if name in _DECIDED:
        decided = {row.id for row in rows if row.name in _DECIDED}
        for row in rows:
            waiting = row.name == ASKED and row.to == tag and now - row.at < ASKED_FOR
            if waiting and row.id not in decided:
                return POLL_WAITING_MS
    if any(
        row.name != ASKED and row.to in (tag, EVERYONE) and now - row.at < _BUSY_FOR for row in rows
    ):
        return POLL_BUSY_MS
    return POLL_QUIET_MS
