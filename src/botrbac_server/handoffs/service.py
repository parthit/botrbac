"""Handoffs: work given to another assistant, with exactly the files it needs.

The record (records.py) is the grant. There is no second list of what was handed over, so
there is nothing to forget to take back: every call reads the record first, and it opens
something only while all of this holds. The record is whole; it is accepted or being worked
on, and not paused; its end has not come; the caller is the very assistant (or computer) it
was accepted for; the pairing it was sent under is still on; the assistant it came from is
still connected and its person's Google Drive still answers. Then each file is checked again
in guard.py.

Who does what:

- The functions for the pages take the person's address, and refuse while an assistant or a
  token is calling. Approving, accepting, sending a result, a higher limit, a later end, one
  more file and running freely are only here.
- The functions for tools take an `Agent`: who is calling, from the call itself.

Between two people nothing an assistant wrote reaches the other side unless its person sent
it, but for a short status line, and while both people run the handoff freely (free.py).
Anything that looks like a secret is held for its own person, always. The other side sees
nothing of what is held, not even that there is something.
"""

import copy
import hashlib
import hmac
import json
import logging
import secrets
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any

from ..audit import app_tag, audit_owner
from ..bridge.common import _id, _iso, counted_as, one_line, person_only
from ..config import Role
from ..drive_client import FOLDER_MIME, DriveNotFoundError
from ..events import Emit
from ..external import (
    GUEST_WRITES_PER_HOUR,
    SHARED_END,
    SHARED_START,
    SharedAccessError,
    acting_as,
    normalize_email,
)
from ..jsontext import json_object
from ..limits import (
    BYTES,
    CHANGES,
    MESSAGES,
    MOST,
    READS,
    LimitError,
    Limits,
    Meter,
    Subject,
    may_have_happened,
    metering,
    size_of,
)
from ..limits import used_text as limit_used_text
from ..policy import TELL_HUMAN
from ..scope import ForbiddenError, InvalidInputError, OutOfScopeError, validate_drive_id
from ..service import SHORTCUT_MIME
from ..tasks import is_task_id
from ..untrusted import wrap
from . import code, free, proof, shared, talk
from .guard import ALLOWED, PICKED, HandedFiles, Opening
from .records import (
    ACCEPTED,
    AGENT,
    CANCELLED,
    CLOSED,
    DAY,
    DECLINED,
    DRAFT,
    EXPIRED,
    FINAL,
    ISOLATED,
    LONGEST,
    MAX_BACKUPS,
    MAX_BRIEF,
    MAX_FILES,
    MAX_TITLE,
    NOT_ISOLATED,
    OFFERED,
    OPEN,
    RECEIVER,
    RETURNED,
    SENDER,
    SENDING_AGENT,
    SERVER,
    WORKING,
    Book,
    HandoffError,
    Record,
    _limit,
    gone,
    invalid,
    is_computer_id,
    looks_like_id,
    move,
    new_id,
    not_found,
    note,
    own,
    side_of,
    stands,
    upload_of,
    view,
)

logger = logging.getLogger(__name__)

# How long it runs when nobody said, and how long each person asked has to accept.
LASTS = 3 * DAY
# How many other files one handoff can ask its sender for.
MAX_ASKED = 10
ACCEPT_WITHIN = DAY
DRAFT_LASTS = 14 * DAY
# Code whose pieces have not all come by then never will: it goes, and they do.
PIECES_WITHIN = 3600
INVITE_LASTS = 7 * DAY
# How long code that a person accepted on the page waits for their computer to get it.
APPLY_WITHIN = 7 * DAY
# A run whose time is up waits this long for its person to add some.
TIME_WAITS = 3 * DAY
MAX_QUESTIONS = 5
MAX_STATUS = 500
MAX_LEDGER = 500
MAX_RESULT_FILES = 5
RESULT_BYTES = 3 * 1024 * 1024
# New handoffs one person's assistants and computers may write in a day.
WRITTEN_PER_DAY = 50

KINDS = ("status", "question", "answer", "message", "again")

_EDITORS = (Role.EDITOR, Role.ADMIN)


@dataclass(frozen=True)
class Agent:
    """An assistant (its grant id) or a computer (its terminal id), and whose it is."""

    email: str
    id: str
    name: str
    level: Role | None = None

    @property
    def is_computer(self) -> bool:
        return is_computer_id(self.id)

    def party(self) -> dict[str, Any]:
        where = "terminal" if self.is_computer else "grant"
        return {"email": self.email, where: self.id, "name": self.name}


def _address(value: object) -> str:
    try:
        return normalize_email(value)
    except SharedAccessError:
        raise invalid("to must be an email address, or one of your own assistants.") from None


def _amounts(given: object) -> dict[str, Any]:
    """The limits a person or an assistant chose, checked. Messages always have one."""
    chosen = dict(given) if isinstance(given, dict) else {}
    if given is not None and not isinstance(given, dict):
        raise invalid("limits must be an object.")
    out: dict[str, Any] = {"messages": free.MESSAGES, "at_limit": "ask"}
    for name, value in chosen.items():
        amount = name in MOST and type(value) is int and 0 < value <= MOST[name]
        if amount or (name == "at_limit" and value in ("ask", "stop")):
            out[name] = value
        elif value is not None:
            raise invalid("Each limit is a whole number of 1 or more.", field=str(name)[:40])
    return out


class Handoffs:
    # The events that time alone can cause (events.Due).
    events = frozenset({"handoff.offered", "handoff.ended"})

    def __init__(
        self,
        store: Any,
        encryption_key: str,
        *,
        mailbox: Any,
        limits: Limits,
        files: HandedFiles,
        clock: Callable[[], float],
        base_url: str = "",
        known: Callable[[str], bool],
        has_drive: Callable[[str], bool],
        may_sign_in: Callable[[str], bool],
        drops: Any = None,
        notify: Callable[[str, str], Any] | None = None,
        charge_write: Callable[[str], int] | None = None,
    ) -> None:
        self.store = store
        self.book = Book(store, encryption_key, clock)
        self.talks = talk.Talk(self.book)
        self.mailbox = mailbox
        self.limits = limits
        self.files = files
        self.clock = clock
        self.base_url = base_url.rstrip("/")
        self.known = known
        self.has_drive = has_drive
        self.may_sign_in = may_sign_in
        self.drops = drops
        self.notify = notify
        # As the sender: one more write by this guest in the hour.
        self.charge_write = charge_write
        self.free = free.Free(self)
        self.code = code.Code(self)
        # What a connected app is now, and a person's apps and computers. server.py sets them.
        self.connection: Callable[[str], tuple[str, Role, dict[str, bool], str | None] | None]
        self.connection = lambda _grant: None
        self.grants: Callable[[str], Iterable[Any]] = lambda _email: ()
        # Turns one part on or off for one app of this person.
        self.switch: Callable[[str, str, str, bool], bool] = lambda *_: False
        self.computer: Callable[[str], Any] = lambda _terminal: None
        self.computers: Callable[[str], Iterable[Any]] = lambda _email: ()
        # Notes that a person has handoffs now, so that their assistants list the tools.
        self.used: Callable[[str], None] | None = None
        # The task lists two people share (shared.py). server.py makes it: it needs Tasks.
        self.shared: shared.Shared | None = None
        self.emit: Emit | None = None
        self.on_waiting: Callable[[str], None] | None = None

    address = staticmethod(_address)
    amounts = staticmethod(_amounts)

    @staticmethod
    def edits(level: Role | None) -> bool:
        """Whether an assistant of this level may change a file."""
        return level in _EDITORS

    @staticmethod
    def handed_text(found: dict[str, Any], file_id: str, *, theirs: bool) -> dict[str, Any]:
        return handed_text(found, file_id, theirs=theirs)

    def _now(self) -> float:
        return float(self.clock())

    # ---- who -----------------------------------------------------------------------------

    def agent(self, agent_id: object) -> Agent | None:
        """The assistant or computer with this id, while it is connected. None for one on a
        file list: it reaches that list and nothing else."""
        if not isinstance(agent_id, str) or not agent_id:
            return None
        if is_computer_id(agent_id):
            found = self.computer(agent_id)
            return Agent(found.email, found.id, one_line(found.name, 100)) if found else None
        connection = self.connection(agent_id)
        if connection is None or connection[3] is not None:
            return None
        return Agent(connection[0], agent_id, "", connection[1])

    def agent_for(self, email: str, given: object) -> Agent:
        """One of this person's own, by its id or by a name only one of them has."""
        wanted = given.strip() if isinstance(given, str) else ""
        mine = [
            Agent(email, g.id, one_line(g.client_name, 100), Role(g.role))
            for g in self.grants(email)
            if not g.agent_role
        ]
        found = [a for a in mine if a.id == wanted]
        if not found and is_computer_id(wanted):
            computer = self.agent(wanted)
            found = [computer] if computer is not None and computer.email == email else []
        if not found:
            found = [a for a in mine if a.name.casefold() == wanted.casefold()]
        if len(found) != 1:
            names = ", ".join(sorted({a.name for a in mine})) or "none"
            raise invalid(
                "Name one connected assistant by its id"
                + (", because two have that name." if found else f". Connected: {names}.")
            )
        return found[0]

    def is_on(self, agent_id: str, part: str = "handoffs") -> bool:
        """Whether this part is on for this app. A computer has no such switch."""
        if is_computer_id(agent_id):
            return True
        connection = self.connection(agent_id)
        return connection is not None and connection[2].get(part) is True

    @contextmanager
    def turned_on(
        self, email: str, agents: Iterable[Agent], parts: tuple[str, ...] = ("handoffs",)
    ) -> Iterator[None]:
        """The person picked these on a page, which said that it turns these parts on for
        them. Off again when what they were picked for does not come about."""
        person_only()
        ids = dict.fromkeys(one.id for one in agents)
        off = [(one, part) for one in ids for part in parts if not self.is_on(one, part)]
        done: list[tuple[str, str]] = []
        try:
            for one, part in off:
                if not self.switch(email, one, part, True):
                    raise invalid("That assistant is not connected any more.")
                done.append((one, part))
            yield
        except BaseException:
            for one, part in done:
                self.switch(email, one, part, False)
            raise

    def could_receive(self, email: str, agent_id: str, kind: str) -> bool:
        """`can_receive`, whether Handoffs are on for it or not: what a person may pick."""
        found = self.agent(agent_id)
        return found is not None and found.email == email and found.is_computer == (kind == "code")

    def can_receive(self, email: str, agent_id: str, kind: str) -> bool:
        """Whether this one of theirs can take a handoff of this kind now."""
        return self.could_receive(email, agent_id, kind) and self.is_on(agent_id)

    def _connected(self, who: dict[str, Any]) -> bool:
        """The assistant or computer a side works with is still connected. A side with none
        (a person wrote it on the dashboard) has nothing that could be disconnected."""
        for name in ("grant", "terminal"):
            agent_id = who.get(name)
            if agent_id:
                found = self.agent(agent_id)
                if found is None or found.email != who["email"]:
                    return False
        return True

    @staticmethod
    def _agent_side(record: Record, agent: Agent) -> str | None:
        """Which side of the record this assistant or computer is. Being another assistant
        of the same person is not enough."""
        name = "terminal" if agent.is_computer else "grant"
        sender, receiver = record["from"], record["to"]
        if agent.email == sender["email"] and sender.get(name) == agent.id:
            return "from"
        if agent.email != receiver.get("email") or side_of(record, agent.email) is None:
            return None
        if record["state"] == DRAFT or record.get("unopened"):
            return None
        chosen = receiver.get(name)
        if chosen == agent.id:
            return "to"
        # Code offered to a person can be looked at from any of their computers before one
        # of them takes it.
        waits = record["state"] == OFFERED and record["kind"] == "code" and not chosen
        return "to" if waits and agent.is_computer else None

    # ---- the record as it stands now -----------------------------------------------------

    def _link_of(self, record: Record) -> dict[str, Any] | None:
        return self.free.link(
            record["link_id"], record["from"]["email"], str(record["to"].get("email"))
        )

    def _between(self, one: str, other: str) -> str | None:
        link = self.free.between(one, other)
        return str(link["link_id"]) if link is not None else None

    def _lapse(self, record: Record, now: float) -> str | None:
        """What time or an ended pairing does to the record, done in place. Says what, or
        None when nothing is due."""
        state = record["state"]
        if state in FINAL:
            return None
        if state == DRAFT:
            coming = record["kind"] == "code" and not record["bundle"]["ready"]
            if now >= record["created_at"] + (PIECES_WITHIN if coming else DRAFT_LASTS):
                move(record, CANCELLED, SERVER, now, "time")
                return "ended"
            return None
        if not record["link_id"] and not own(record) and not record["unopened"]:
            # It began with an invite link. If they paired since, it ends with that now.
            record["link_id"] = self._between(record["from"]["email"], record["to"]["email"])
            if record["link_id"]:
                return "paired"
        if record["link_id"] and self._link_of(record) is None:
            move(record, CANCELLED, SERVER, now, "unpaired")
            return "ended"
        if state == OFFERED and now >= min(record["accept_by"], record["ends_at"]):
            if record["backups"] and now < record["ends_at"]:
                return self._next(record, now)
            move(record, EXPIRED, SERVER, now)
            return "ended"
        if state in OPEN and now >= record["ends_at"]:
            if record["mode"] != "free" or now >= min(
                record["ends_at"] + TIME_WAITS, record["created_at"] + LONGEST
            ):
                move(record, EXPIRED, SERVER, now)
                return "ended"
            if record["paused"] is None:
                record["paused"] = "time"
                note(record, "paused", SERVER, now, "time")
                return "paused"
        if state in OPEN and record["paused"] == "limit" and not self._is_out(record):
            # The person allowed more, on this page or in their Inbox.
            if not self.free.within(record, self._link_of(record), more=1):
                return self._ask_receiver(record, {"more": True})
            record["given"] += 1
            record["paused"] = None
            note(record, "resumed", SENDER, now)
            return "resumed"
        if state == RETURNED and now >= record["created_at"] + LONGEST:
            move(record, EXPIRED, SERVER, now)
            return "ended"
        return None

    def _next(self, record: Record, now: float) -> str:
        """The offer goes to the next backup. An accept by the one before is refused by who it
        is now for. The turn stays: a new number would say that it was with somebody else."""
        email = record["backups"].pop(0)
        move(record, OFFERED, SERVER, now, "next")
        link_id = self._between(record["from"]["email"], email)
        record["to"] = {"email": email, "name": ""}
        record["link_id"] = link_id
        record["unopened"] = link_id is None
        record["free"]["to"] = None
        record["accept_by"] = min(int(now) + record["accept_within"], record["ends_at"])
        return "offered"

    def _settled(self, record: Record) -> Record:
        """The record after whatever has come due was done and told."""
        for _ in range(MAX_BACKUPS + 2):
            now, happened = self._now(), None
            if self._lapse(copy.deepcopy(record), now) is None:
                return record

            def edit(found: Record, now: float = now) -> bool:
                nonlocal happened
                happened = self._lapse(found, now)
                return happened is not None

            record = self.book.change(record["id"], edit)
            if happened == "offered":
                self._row(record, "handoff_next", only="from")
                self._offered(record)
            elif happened == "ended":
                self._ended(record)
            elif happened == "paused":
                self._paused(record)
            elif happened == "asked":
                self._asked_receiver(record)
        return record

    def _current(self, handoff_id: object) -> Record:
        record = self.book.get(handoff_id)
        if record is None:
            raise not_found()
        return self._settled(record)

    def is_live(self, handoff_id: str) -> bool:
        """Not over, also when nobody has looked since its time ended."""
        record = self.book.get(handoff_id)
        if record is None or record["state"] in FINAL:
            return False
        return self._lapse(copy.deepcopy(record), self._now()) != "ended"

    def mode(self, record: Record) -> str:
        needed = record["mode"] == "free" and record["link_id"]
        return self.free.mode(record, self._link_of(record) if needed else None)

    def _direct(self, record: Record, side: str, run: str | None = "") -> bool:
        """Whether what this side's assistant writes goes to the other side without a person.
        `run`: as in `Free.lifted`."""
        if own(record):
            return True
        needed = record["mode"] == "free" and record["link_id"]
        link = self._link_of(record) if needed else None
        return self.free.lifted(record, side, link, self._now(), run)

    def seen(self, record: Record, side: str, run: str | None = None) -> dict[str, Any]:
        """What Run freely comes to for one side at this moment: `mode` is "free" only while
        nobody is asked about what this side does (`run`: about what that run does), and `free`
        says who turned it on, where their own side may run, and why they are asked all the
        same."""
        noted, now = record["free"], self._now()
        # While it is only offered nothing is noted yet, and the pairing says what will count.
        noted_or_soon = any(noted.values()) or record["state"] == OFFERED
        needed = record["link_id"] and (record["mode"] == "free" or noted_or_soon)
        link = self._link_of(record) if needed else None
        on = self.free.mode(record, link) == "free"
        lifted = self.free.lifted(record, side, link, now, None)
        goes = lifted if run is None else self.free.lifted(record, side, link, now, run)
        busy = OPEN if side == "to" else (*OPEN, RETURNED)
        them = "to" if side == "from" else "from"
        return {
            "mode": "free" if goes else "ask",
            "free": {
                "you": self.free._stands(record, side, link),
                "them": self.free._stands(record, them, link),
                "on": on,
                "where": self.free.where(record, side, link),
                "note": free.WAITS if on and not lifted and record["state"] in busy else "",
                "warning": free.NOT_ISOLATED,
            },
        }

    # ---- limits --------------------------------------------------------------------------

    def begin_limits(self, record: Record) -> None:
        self.limits.begin(self._subject(record), _limit(record))

    def _subject(self, record: Record) -> Subject:
        return Subject(record["from"]["email"], "handoff", record["id"], marked=True)

    def _is_out(self, record: Record) -> bool:
        try:
            limit = self.limits.read(self._subject(record))
        except LimitError:
            return True
        return limit is not None and bool(limit.out)

    def _hit(self, record: Record, exc: LimitError) -> HandoffError:
        """A limit refused. Everything about the handoff waits for its person from here."""
        if exc.code != "limit_reached":
            return HandoffError(exc.code, exc.message)
        now, hit = self._now(), False

        def edit(found: Record) -> bool:
            nonlocal hit
            hit = found["state"] in OPEN and found["paused"] is None
            if hit:
                found["paused"] = "limit"
                note(found, "paused", SERVER, now, "limit")
            return hit

        record = self.book.change(record["id"], edit)
        if hit:
            self._paused(record)
        return self._waits(record)

    def _waits(self, record: Record) -> HandoffError:
        said = {
            "limit": "What was allowed for this handoff is used up.",
            "time": "The time allowed for this handoff is over.",
            "loop": "The two sides kept saying the same or got nowhere, so it was stopped there.",
        }[record["paused"]]
        return HandoffError(
            "limit_reached" if record["paused"] == "limit" else "handoff_paused",
            f"{said} It is paused, and both people were told. Do not call this again until your "
            "human says that it goes on.",
            paused=record["paused"],
            retryable=False,
        )

    def _used(self, record: Record) -> str:
        subject = self._subject(record)
        try:
            limit = self.limits.read(subject)
        except LimitError:
            return ""
        if limit is None:
            return ""
        used = self.limits.used(subject.email, {subject.name: limit}).get(subject.name, {})
        return limit_used_text(limit, used)

    # ---- telling -------------------------------------------------------------------------

    def _row(
        self,
        record: Record,
        action: str,
        *,
        only: str | None = None,
        decision: Any = "allow",
        **more: str | None,
    ) -> None:
        """A row on each person's Activity: ids and addresses, never words."""
        sides = [only] if only else ["from"] if own(record) else ["from", "to"]
        for name in sides:
            email = record[name].get("email")
            if not email or name == "to" and (record["state"] == DRAFT or record.get("unopened")):
                continue
            other = record["to" if name == "from" else "from"].get("email")
            with acting_as(email):
                audit_owner(
                    action,
                    decision,
                    handoff_id=record["id"],
                    person=None if own(record) else other,
                    side=name,
                    **more,
                )

    def _list_for(self, email: str, handoff_id: str) -> None:
        self.book.list_for(email, handoff_id)
        if self.used is not None:
            self.used(email)

    def _tell_person(self, email: str | None, record: Record) -> None:
        if self.notify is not None and email:
            self.notify(email, f"handoff:{record['id']}")

    def _event(self, record: Record, side: str, name: str, once: str) -> None:
        """An event for the assistant on one side. Ids only; it reads the rest itself."""
        who = record[side]
        if self.emit is not None and who.get("grant"):
            self.emit(
                who["email"], name, record["id"], to=who["grant"], once=f"{record['id']}:{once}"
            )

    def _wake(self, record: Record, side: str) -> None:
        """Something was said to this side. Until its assistant read the handoff again there
        is one event, however much is said. The record is read afresh, after the words were
        stored: an assistant that read it before this will hear, and one after has them."""
        now = self.book.get(record["id"])
        if now is not None:
            self._event(now, side, "handoff.message", f"said:{side}:{now['read'][side]}")

    def _wait(self, record: Record) -> None:
        if self.on_waiting is not None:
            self.on_waiting(record["from"]["email"])

    def _offered(self, record: Record) -> None:
        """It is with the next receiver now."""
        self._wait(record)
        if record.get("unopened"):
            return  # by invite link: they see it once they used the link
        to = record["to"]["email"]
        self._list_for(to, record["id"])
        if own(record):
            self._event(record, "to", "handoff.offered", f"offered:{record['turn']}")
            return
        self._row(record, "handoff_received", only="to")
        if not self._accept_by_rule(record):
            self._tell_person(to, record)

    def _ended(self, record: Record) -> None:
        """It is over, however that came about. The next call finds that by itself; this
        tidies up and tells."""
        self.limits.forget(self._subject(record))
        self._drop_parts(record)
        why = record["history"][-1].get("why")
        if record["state"] != CLOSED:
            self._row(record, f"handoff_{record['state']}", reason=why)
        for side in ("from", "to"):
            self._event(record, side, "handoff.ended", "ended")
        if record["history"][-1]["by"] == SERVER and not own(record):
            self._tell_person(record["from"]["email"], record)

    def _paused(self, record: Record) -> None:
        self._row(record, "handoff_paused", reason=record["paused"])
        for side in ("from",) if own(record) else ("from", "to"):
            self._tell_person(record[side].get("email"), record)

    # ---- the pages: reading -----------------------------------------------------------------

    def _of_person(self, email: str, handoff_id: object) -> tuple[Record, str]:
        person_only()
        record = self._current(handoff_id)
        side = side_of(record, email)
        if side is None:
            raise not_found()
        return record, side

    def _shown(self, record: Record, side: str) -> dict[str, Any]:
        """One side's page of it, with what waits for this person."""
        seen = self.seen(record, side)
        used, now = self._used(record), self._now()
        out = view(record, side, mode=seen["mode"], now=now, used_text=used)
        waiting: list[dict[str, Any]] = []
        for one in record["held"]:
            if one["by"] == side or own(record):
                waiting.append(
                    {k: one[k] for k in ("id", "kind", "text", "found")}
                    | {"what": "secret" if one["found"] else "note"}
                )
        out["held"] = waiting
        # The files that were changed through this handoff, whatever anyone says about it.
        written = {row["item"] for row in record["ledger"]}
        out["edited"] = [
            {"id": item["id"], "name": item["name"]}
            for item in record["items"]
            if item["id"] in written
        ]
        if side == "from" and (until := self.apply_until(record)):
            out["apply_until"] = _iso(until)
        if side == "from" or own(record):
            out["found"] = record["found"]
        if side == "from":
            out["asked_files"] = self._asked_files(record)
            # What this person asked of the other one, over what is accepted by itself.
            out["waits_for_them"] = [h["text"] for h in record["held"] if h["kind"] == "more"]
        if record["state"] == OFFERED:
            out["will"] = self._will(record, side)
        result = record["result"]
        if result is not None and not result["sent"] and (side == "to" or own(record)):
            out["result_draft"] = {
                k: result[k]
                for k in ("summary", "changed", "tests", "found", "parts", "size", "code")
                if k in result
            } | {"files": [{k: f[k] for k in ("name", "mime", "size")} for f in result["files"]]}
        for row, question in zip(
            out["questions"],
            [q for q in record["questions"] if q["by"] == side or q["state"] in _ASKED],
            strict=True,
        ):
            if question["by"] != side and question["draft"]:
                row["draft"] = question["draft"]
            if question["by"] == side and question["found"]:
                row["found"] = question["found"]
        out["free"] = seen["free"]
        return out

    def list_for(self, email: str) -> list[dict[str, Any]]:
        """Every handoff this person may see, newest first."""
        person_only()
        out = []
        for found in self.book.of(email):
            record = self._settled(found)
            side = side_of(record, email)
            if side is not None:
                mode = "free" if not own(record) and self._direct(record, side, None) else "ask"
                row = view(record, side, mode=mode, now=self._now())
                # How many of this person's own messages wait for them, for the Inbox.
                row["held"] = len([1 for h in record["held"] if h["by"] == side or own(record)])
                if side == "from":
                    row["asked_files"] = self._asked_files(record)
                out.append(row)
        return out

    def export(self, email: str) -> list[dict[str, Any]]:
        """For a copy of the person's data: each handoff as they see it, with what was said."""
        out = []
        for row in self.list_for(email):
            out.append({**self.view(email, row["id"]), "messages": self.talk(email, row["id"])})
        if self.shared is not None:
            out.extend({"shared_list": one} for one in self.shared.lists_for(email))
        return out

    def drafts(self, email: str) -> list[dict[str, Any]]:
        """What waits for this person to send it. Code whose pieces are still on their way, or
        never all came, is not among them."""
        return [
            one
            for one in self.list_for(email)
            if one["state"] == DRAFT and one.get("ready") is not False
        ]

    def view(self, email: str, handoff_id: str) -> dict[str, Any]:
        return self._shown(*self._of_person(email, handoff_id))

    def talk(self, email: str, handoff_id: str, after: int = 0) -> list[dict[str, Any]]:
        """The whole conversation, for the person on either side."""
        record, side = self._of_person(email, handoff_id)
        return self.talks.shown(record["id"], side, after=after)

    # ---- writing one ---------------------------------------------------------------------

    def _blank(self, sender: dict[str, Any], to: dict[str, Any], kind: str) -> Record:
        now = int(self._now())
        return {
            "id": new_id(),
            "v": 1,
            "from": sender,
            "to": to,
            "backups": [],
            "link_id": None,
            "unopened": False,
            "invites": {},
            # The assistant that wrote it: its own reach goes on counting.
            "drafted_by": None,
            "title": "",
            "brief": "",
            "items": [],
            "limits": _amounts(None),
            # Seconds it runs once sent, when a person or an assistant chose; or its end.
            "lasts": None,
            "ends_at": None,
            "accept_within": ACCEPT_WITHIN,
            "accept_by": None,
            "mode": "ask",
            "free": {"from": None, "to": None},
            # Accepted by the rule of the receiving person: when, and how often its limits were
            # given since. It stays within that rule until they say otherwise (`_beyond`).
            "by_rule": False,
            "accepted_at": 0,
            "given": 1,
            "kind": kind,
            "sealed": False,
            "bundle": {},
            "state": DRAFT,
            "turn": 1,
            "paused": None,
            "questions": [],
            "held": [],
            "found": [],
            "result": None,
            "again": [],
            "ledger": [],
            # Files the receiving assistant asked for that were not handed over.
            "asked_for": [],
            "opened": {},
            "proof": {"accept": None, "return": None},
            "where": NOT_ISOLATED,
            "where_checks": {},
            # The run that is called isolated, and all that were ever started (code.py).
            "where_run": "",
            "where_runs": {},
            # Code: how long each piece is that came, by its place.
            "pieces": {},
            # A result that is on its way: which try it is, by turn, and the ones it replaced.
            "uploads": {},
            "said": 0,
            # Up to where each side's assistant has read what was said (_wake).
            "read": {"from": 0, "to": 0},
            "recent": [],
            "quiet": 0,
            "created_at": now,
            "history": [{"at": now, "what": DRAFT, "by": SENDER}],
        }

    def _count_written(self, email: str) -> None:
        day = int(self._now() // DAY)
        key = f"rl:handoffs:{counted_as(email)}:{day}"
        if self.store.incr(key, ex=DAY + 60) > WRITTEN_PER_DAY:
            raise HandoffError(
                "rate_limited", f"At most {WRITTEN_PER_DAY} handoffs a day can be written."
            )

    def time(self, hours: object, ends_at: object = None) -> tuple[int | None, int | None]:
        """(seconds, end) as chosen. Neither is over LONGEST."""
        if ends_at is not None:
            if type(ends_at) is not int or not self._now() < ends_at <= self._now() + LONGEST:
                raise invalid("The end must be within the next 30 days.", field="ends_at")
            return ends_at - int(self._now()), ends_at
        if hours is None:
            return None, None
        if type(hours) is not int or not 1 <= hours <= LONGEST // 3600:
            raise invalid("Choose from 1 to 720 hours.", field="hours")
        return hours * 3600, None

    def _items(
        self, email: str, wanted: object, *, person: bool, level: Role | None
    ) -> list[dict[str, Any]]:
        """The files as they will be handed over. One the sender may not hand over raises
        OutOfScopeError for an assistant, which asks its person for it as any read does."""
        if not isinstance(wanted, list) or not all(isinstance(one, dict) for one in wanted):
            raise invalid("files must be a list of {id, may}.")
        chosen: dict[str, str] = {}
        for one in wanted:
            may = one.get("may") or "read"
            if may not in ("read", "edit"):
                raise invalid("may is read or edit.")
            try:
                chosen[validate_drive_id(one.get("id"), "files")] = may
            except InvalidInputError as exc:
                raise invalid(str(exc)) from None
        if len(chosen) > MAX_FILES:
            raise invalid(f"A handoff holds at most {MAX_FILES} files.")
        if not person and "edit" in chosen.values() and level not in _EDITORS:
            raise HandoffError(
                "permission_denied",
                "You may only read, so you cannot hand over a file to be edited.",
            )
        marks = self.files.marks(email, list(chosen)) if chosen else {}
        items = []
        for file_id, may in chosen.items():
            allowed = self.files.reaches(Opening(email, None, {file_id: ""}), file_id)
            if not allowed and not person and not self.files.on_list(email, file_id):
                # Before anything is said about what it is.
                raise OutOfScopeError(file_id)
            found = marks[file_id]
            if not isinstance(found, dict):
                raise invalid("One of the files is gone, or Google Drive did not answer.")
            if found["mime"] in (FOLDER_MIME, SHORTCUT_MIME):
                raise invalid("Only files can be handed over, not folders or shortcuts.")
            if not allowed and not person:
                raise OutOfScopeError(file_id)
            basis = ALLOWED if allowed else PICKED
            if basis == PICKED and not self.files.reaches(
                Opening(email, None, {file_id: ""}, frozenset({file_id})), file_id
            ):
                raise invalid("One of the files is kept out of what your assistants may open.")
            items.append(
                {
                    "id": file_id,
                    "name": found["name"],
                    "mime": found["mime"],
                    "may": may,
                    "basis": basis,
                    "sent": {"revision": found["revision"], "checksum": found["checksum"]},
                }
            )
        return items

    @staticmethod
    def _secrets_of(record: Record) -> list[dict[str, Any]]:
        words = talk.secrets_in(title=record["title"], brief=record["brief"])
        names = [
            {**one, "where": item["name"]}
            for item in record["items"]
            for one in talk.secrets_in(name=item["name"])
        ]
        return [{**one, "file": False} for one in words] + [{**one, "file": True} for one in names]

    def create(
        self,
        agent: Agent,
        to: str,
        title: str,
        brief: str = "",
        files: list[dict[str, Any]] | None = None,
        limits: dict[str, Any] | None = None,
        hours: int | None = None,
    ) -> dict[str, Any]:
        """An assistant hands work over. To another of its person's assistants it goes now;
        to another person it is a draft that only its own person can send."""
        other: Agent | None = None
        if "@" in to:
            address = _address(to)
            if address == agent.email:
                raise invalid("To hand work to one of your human’s own assistants, name it.")
            receiver: dict[str, Any] = {"email": address, "name": ""}
        else:
            other = self.agent_for(agent.email, to)
            if other.id == agent.id:
                raise invalid("That is you. Name another assistant.")
            if not self.can_receive(agent.email, other.id, "files"):
                if self.could_receive(agent.email, other.id, "files"):
                    raise invalid(
                        "Handoffs are off for that assistant. Your human turns them on, on its "
                        f"card: {self.base_url}/connections#assistants. Then call this again."
                    )
                raise invalid("That assistant cannot receive handoffs.")
            receiver = other.party()
        record = self._blank(agent.party(), receiver, "files")
        record["drafted_by"] = agent.id
        record["title"] = " ".join(talk.clean(title, MAX_TITLE, "title").split())
        record["brief"] = talk.clean(brief, MAX_BRIEF, "brief") if brief else ""
        record["limits"] = _amounts(limits)
        record["lasts"], record["ends_at"] = self.time(hours)
        record["items"] = self._items(agent.email, files or [], person=False, level=agent.level)
        self._count_written(agent.email)
        if other is not None:
            self._open_to(other, record["items"])
            self._start_own(record)
            return self._for_agent(record, "from")
        record["found"] = self._secrets_of(record)
        self._save_draft(record, "handoff_drafted")
        return {
            **self._for_agent(record, "from"),
            "status": "waiting_for_human",
            "approve_url": self.link_to(record),
            "message": "Your human has to read this and send it. Show them approve_url.",
        }

    def _open_to(self, other: Agent, items: list[dict[str, Any]]) -> None:
        """An item can be open to one assistant only. It may not open it to another."""
        for item in items:
            one = Opening(other.email, None, {item["id"]: ""}, receiver=app_tag(other.id))
            if not self.files.reaches(one, item["id"]):
                raise invalid(
                    f"“{one_line(item['name'], 100)}” is open to you, but not to that assistant. "
                    "Your human can open it to all of them under Files, Allowed."
                )

    def _start_own(self, record: Record) -> None:
        """Between one person's own assistants there is nobody to ask."""
        now = self._now()
        record["state"] = OFFERED
        note(record, OFFERED, SENDING_AGENT, now)
        self._fix_times(record, now)
        self.begin_limits(record)
        self.book.add(record)
        self._list_for(record["from"]["email"], record["id"])
        self._row(record, "handoff_sent")
        self._offered(record)

    @staticmethod
    def _fix_times(record: Record, now: float) -> None:
        end = record["ends_at"] or int(now) + (record["lasts"] or LASTS)
        record["ends_at"] = min(end, record["created_at"] + LONGEST)
        record["accept_by"] = (
            min(int(now) + record["accept_within"], record["ends_at"])
            if record["backups"] or not own(record) and record["invites"]
            else record["ends_at"]
        )

    def _save_draft(self, record: Record, action: str) -> None:
        self.book.add(record)
        self._list_for(record["from"]["email"], record["id"])
        self._row(record, action, only="from")
        self._wait(record)
        if record["drafted_by"]:
            self._tell_person(record["from"]["email"], record)

    def link_to(self, record: Record) -> str:
        return f"{self.base_url}/handoffs/{record['id']}"

    def _fill(self, record: Record, email: str, form: dict[str, Any]) -> None:
        """A person's form into a draft. Keys that are not given stay as they are."""
        if record["sealed"] and {"to", "backups"} & set(form):
            raise invalid("It is sealed for one computer. Write a new one for somebody else.")
        if "to" in form:
            to = form["to"]
            if isinstance(to, str) and "@" in to:
                address = _address(to)
                if address == email:
                    raise invalid("Choose one of your assistants, or another person’s address.")
                record["to"] = {"email": address, "name": ""}
            else:
                other = self.agent_for(email, to)
                if not self.can_receive(email, other.id, record["kind"]):
                    raise invalid("That assistant cannot receive handoffs.")
                record["to"] = other.party()
        if "assistant" in form and record["drafted_by"] is None:
            # Which of the person's own assistants follows it, if any.
            grant = form["assistant"]
            record["from"] = {"email": email, "name": ""}
            if grant:
                record["from"] = self.agent_for(email, grant).party()
        if record["kind"] == "files":
            if "title" in form:
                record["title"] = " ".join(talk.clean(form["title"], MAX_TITLE, "title").split())
            if "brief" in form:
                text = form["brief"]
                record["brief"] = talk.clean(text, MAX_BRIEF, "brief") if text else ""
            if "items" in form:
                before = {item["id"]: item for item in record["items"]}
                record["items"] = [
                    # What an assistant proposed stays bound to that assistant's own reach.
                    {**item, "basis": before[item["id"]]["basis"]} if item["id"] in before else item
                    for item in self._items(email, form["items"], person=True, level=None)
                ]
        if "limits" in form:
            record["limits"] = _amounts(form["limits"])
        if "hours" in form or "ends_at" in form:
            record["lasts"], record["ends_at"] = self.time(form.get("hours"), form.get("ends_at"))
        if "backups" in form:
            given = form["backups"] or []
            if not isinstance(given, list) or len(given) > MAX_BACKUPS:
                raise invalid(f"Name at most {MAX_BACKUPS} backups.")
            record["backups"] = [_address(one) for one in given]
        if "accept_hours" in form and form["accept_hours"] is not None:
            within, _ = self.time(form["accept_hours"])
            assert within is not None
            record["accept_within"] = within
        everyone = [record["to"].get("email"), *record["backups"]]
        if own(record) and record["backups"] or len(set(everyone)) != len(everyone):
            raise invalid("Backups are other people, each named once.")
        if email in record["backups"]:
            raise invalid("Backups are other people, each named once.")
        if "mode" in form:
            wants = form["mode"] == "free"
            if wants and own(record):
                raise invalid("Your own assistants already work without asking.")
            # Ask me is a choice too: the setting of the pairing does not replace it. None is
            # no choice, so that the setting counts.
            chose = form["mode"] is not None
            where, warned = form.get("where") or ISOLATED, form.get("warned") is True
            chosen = self.free.chosen(wants, where, warned) if chose else None
            record["free"]["from"] = chosen

    def _picked(self, record: Record, email: str, form: dict[str, Any]) -> list[Agent]:
        """Which of their own assistants a person's form names."""
        # One that an assistant wrote stays with that assistant (`_fill`).
        named = [form.get("to"), None if record["drafted_by"] else form.get("assistant")]
        return [self.agent_for(email, one) for one in named if one and "@" not in str(one)]

    def new_draft(self, email: str, form: dict[str, Any]) -> dict[str, Any]:
        """A person writes one on the dashboard. `form`: to (an address, or one of their own
        assistants), title, brief, items [{id, may}], and optional limits, hours or ends_at,
        backups, accept_hours, mode ("ask" or "free"), assistant (which of theirs follows
        it)."""
        person_only()
        if not form.get("to") or not form.get("title"):
            raise invalid("Say who it is for and what the work is.")
        record = self._blank({"email": email, "name": ""}, {"email": None, "name": ""}, "files")
        with self.turned_on(email, self._picked(record, email, form)):
            self._fill(record, email, form)
            record["found"] = [] if own(record) else self._secrets_of(record)
            self._count_written(email)
            self._save_draft(record, "handoff_drafted")
        return self._shown(record, "from")

    def change_draft(self, email: str, handoff_id: str, form: dict[str, Any]) -> dict[str, Any]:
        """Change a draft before it is sent. Whoever has it open has to read it again."""
        record, side = self._of_person(email, handoff_id)
        if side != "from" or record["state"] != DRAFT:
            raise HandoffError("invalid_state", "This was already sent.")
        version = record["v"]

        def edit(found: Record) -> None:
            if found["v"] != version or found["state"] != DRAFT:
                raise HandoffError("retry", "It was just changed. Read it again.")
            found.update(record)

        with self.turned_on(email, self._picked(record, email, form)):
            self._fill(record, email, form)
            record["found"] = [] if own(record) else self._secrets_of(record)
            saved = self.book.change(handoff_id, edit)
        return self._shown(saved, "from")

    # ---- sending it ----------------------------------------------------------------------

    def _digest(self, record: Record) -> str:
        """Everything about the draft and how it will run, so that what is sent is what was on
        the screen."""
        shown = [record, self._will(record)]
        return hashlib.sha256(json.dumps(shown, sort_keys=True).encode()).hexdigest()

    def preview(self, email: str, handoff_id: str) -> tuple[dict[str, Any], str]:
        """What will leave, and the digest that `approve` wants back."""
        record, side = self._of_person(email, handoff_id)
        if side != "from" or record["state"] != DRAFT:
            raise HandoffError("invalid_state", "This was already sent.", state=record["state"])
        shown = self._shown(record, "from")
        shown["lasts"] = record["lasts"] or LASTS
        shown["accept_within"] = record["accept_within"]
        shown["limits"] = {
            name: record["limits"].get(name) for name in ("reads", "changes", "messages")
        } | {"at_limit": record["limits"]["at_limit"]}
        shown["chose_mode"] = record["free"]["from"] is not None
        shown["wants_free"] = bool((record["free"]["from"] or {}).get("id"))
        people = [] if own(record) else [record["to"]["email"], *record["backups"]]
        shown["wants_where"] = (record["free"]["from"] or {}).get("where") or ISOLATED
        shown["will"] = self._will(record)
        # They can only take it through an invite link, or not at all.
        shown["needs_link"] = [one for one in people if self._between(email, one) is None]
        shown["cannot_sign_in"] = [one for one in people if not self.may_sign_in(one)]
        return shown, self._digest(record)

    def _will(self, record: Record, side: str = "from") -> dict[str, Any]:
        """How it will run if it is accepted, as things stand, for both people's page:
        mode      "free", or "ask"
        messages  how many before it pauses and asks
        ends_at   the end that was chosen, once there is one
        lasts     else, or if it comes sooner: for how long, in seconds
        lasts_from  "sent" or "accepted"
        at_most   for a free run not sent yet: it is over this long after it was sent, however
                  late it is accepted
        note      why this side's person is asked all the same, else empty"""
        email, to = record["from"]["email"], record["to"].get("email")
        link = None if own(record) else self.free.between(email, to)
        runs = not own(record) and self.free.will_run(record, link)
        asks = runs and self.free.where(record, side, link) == ISOLATED
        typed, last = record["ends_at"], record["created_at"] + LONGEST
        whole = None if typed else record["lasts"] or LASTS
        if (typed or self._now() + (whole or 0)) > last:
            typed, whole = last, None  # a draft that waited: 30 days count from its writing
        out: dict[str, Any] = {
            "mode": "free" if runs else "ask",
            "messages": record["limits"].get("messages"),
            "ends_at": _iso(typed) if typed else None,
            "lasts": whole,
            "lasts_from": "sent" if whole else None,
            "at_most": None,
            "note": "" if not asks else free.WAITS if side == "from" else free.WILL_WAIT,
        }
        if runs and (whole is None or whole > free.LASTS):
            out.update(lasts=free.LASTS, lasts_from="accepted", at_most=whole)
        return out

    def approve(
        self, email: str, handoff_id: str, digest: str, allow_files: Iterable[str] = ()
    ) -> dict[str, Any]:
        """The person sends it. The answer holds the invite links, once. `allow_files`:
        the files in which something looks like a secret and that go all the same, each by its
        exact name as the person typed it."""
        record, side = self._of_person(email, handoff_id)
        if side != "from":
            raise not_found()
        allowed = frozenset(allow_files)
        self._check_approval(record, digest, allowed)
        ids = [item["id"] for item in record["items"]]
        marks = self.files.marks(email, ids) if ids else {}
        for item in record["items"]:
            found = marks[item["id"]]
            if not isinstance(found, dict) or not self.files.reaches(
                self._opening(record), item["id"]
            ):
                raise invalid(
                    f"“{one_line(item['name'], 100)}” is gone, or can no longer be handed over. "
                    "Take it out, or allow it again."
                )
        now = self._now()
        if record["ends_at"] is not None and record["ends_at"] <= now:
            raise invalid("The end you chose has passed. Choose a later one.")
        people = [] if own(record) else [record["to"]["email"], *record["backups"]]
        links = {
            one: self._new_invite(record["id"], one)
            for one in people
            if self._between(email, one) is None
        }
        if record["to"].get("terminal") and links:
            raise invalid("You are not paired with this person any more, so it cannot be sent.")

        def edit(found: Record) -> None:
            self._check_approval(found, digest, allowed)
            if found["free"]["from"] is None and self._will(found)["mode"] == "ask":
                # It was shown as Ask me, so it stays that until this person says otherwise.
                found["free"]["from"] = self.free.chosen(False)
            move(found, OFFERED, SENDER, now)
            for item in found["items"]:
                mark = marks[item["id"]]
                assert isinstance(mark, dict)
                item["sent"] = {k: mark[k] for k in ("revision", "checksum")}
            found["invites"] = {one: hashed for one, (_token, hashed) in links.items()}
            to = found["to"]["email"]
            found["link_id"] = None if own(found) else self._between(email, to)
            found["unopened"] = not own(found) and found["link_id"] is None
            self._fix_times(found, now)

        record = self.book.change(handoff_id, edit)
        # Only now, from what was sent. Until it is there every call is refused.
        self.begin_limits(record)
        risky = len({one["where"] for one in record["found"]})
        self._row(record, "handoff_sent", only="from", count=str(risky) if risky else None)
        self._offered(record)
        shown = self._shown(self.book.get(handoff_id) or record, "from")
        shown["invite_links"] = [
            {"email": one, "url": f"{self.base_url}/handoff/i/{token}"}
            for one, (token, _hashed) in links.items()
        ]
        return shown

    def _check_approval(self, record: Record, digest: str, allowed: frozenset[str]) -> None:
        if record["state"] != DRAFT:
            raise HandoffError("invalid_state", "This was already sent.", state=record["state"])
        given = digest if isinstance(digest, str) else ""
        if not hmac.compare_digest(self._digest(record).encode(), given.encode()):
            raise HandoffError("changed", "It changed since you opened this page. Read it again.")
        if record["kind"] == "code" and not record["bundle"]["ready"]:
            raise HandoffError("invalid_state", "Not all of it has arrived yet.")
        left = [one for one in record["found"] if not one["file"] or one["where"] not in allowed]
        if left:
            raise HandoffError(
                "held_secret",
                "Something in it looks like a key or a password. Take it out first.",
                found=left,
            )

    # ---- invite links --------------------------------------------------------------------

    @staticmethod
    def _invite_key(token: str) -> str:
        return f"handoff:invite:{hashlib.sha256(token.encode()).hexdigest()}"

    def _new_invite(self, handoff_id: str, email: str) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        key = self._invite_key(token)
        row = json.dumps({"handoff": handoff_id, "email": email})
        self.store.set_if_absent(key, row, ex=INVITE_LASTS)
        return token, key.rpartition(":")[2]

    def use_invite(self, email: str, token: object) -> str | None:
        """After sign-in: the id of the handoff the link is for, or None. None is every other
        case alike: used, expired, made up, for another address, or not their turn yet. The
        link works once, and someone it is not for does not use it up."""
        person_only()
        if not isinstance(token, str) or not 20 <= len(token) <= 100:
            return None
        key = self._invite_key(token)
        try:
            row = json.loads(self.store.get(key) or "null")
        except ValueError:
            return None
        if not isinstance(row, dict) or row.get("email") != email:
            return None
        hashed = key.rpartition(":")[2]
        try:
            record = self._current(row.get("handoff"))
        except HandoffError:
            return None

        def fits(found: Record) -> bool:
            return bool(
                found["state"] == OFFERED
                and found["unopened"]
                and found["to"]["email"] == email
                and found["invites"].get(email) == hashed
            )

        if not fits(record) or self.store.getdel(key) is None:
            return None

        def edit(found: Record) -> None:
            if not fits(found):
                raise not_found()
            found["unopened"] = False
            found["invites"].pop(email)

        try:
            record = self.book.change(record["id"], edit)
        except HandoffError:
            return None
        self._list_for(email, record["id"])
        self._row(record, "handoff_received", only="to")
        self._row(record, "handoff_link_used", only="from")
        return str(record["id"])

    # ---- the receiving person ------------------------------------------------------------

    def accept(
        self,
        email: str,
        handoff_id: str,
        turn: int,
        grant: str,
        mode: str | None = None,
        where: str = ISOLATED,
        warned: bool = False,
    ) -> dict[str, Any]:
        """The person takes it for one of their assistants (or computers). `turn` is the one
        their page showed. `mode`: "free" or "ask" for this handoff, or None for what they set
        for this pairing. `where` and `warned`: as in `set_free`."""
        if mode not in (None, "free", "ask"):
            raise invalid("mode is free or ask.", field="mode")
        choice = self.free.chosen(mode == "free", where, warned) if mode else None
        record, side = self._of_person(email, handoff_id)
        if side != "to" or own(record):
            raise not_found()
        agent = self.agent_for(email, grant)
        if not self.could_receive(email, agent.id, record["kind"]):
            raise invalid("That assistant cannot take this. Choose another.")
        edits = record["kind"] == "files" and any(i["may"] == "edit" for i in record["items"])
        if edits and agent.level not in _EDITORS:
            raise invalid("That assistant may only read, and this has files to edit.")
        chosen = record["to"].get("terminal")
        if chosen and chosen != agent.id:
            raise invalid("This was sent to another of your computers.")
        with self.turned_on(email, [agent]):
            taken = self._accept(record, turn, agent, RECEIVER, choice)
        return self._shown(taken, "to")

    def _accept(
        self,
        record: Record,
        turn: object,
        agent: Agent,
        who: str,
        choice: dict[str, Any] | None = None,
    ) -> Record:
        now = self._now()
        report = self._report_accept(record)

        def edit(found: Record) -> None:
            if found["state"] != OFFERED or type(turn) is not int or found["turn"] != turn:
                raise HandoffError(
                    "invalid_state",
                    "This is no longer yours to accept.",
                    state=found["state"],
                )
            if found["to"].get("email") != agent.email or found["unopened"]:
                raise not_found()
            if now >= min(found["accept_by"], found["ends_at"]):
                raise HandoffError("invalid_state", "The time to accept this is over.")
            move(found, ACCEPTED, who, now)
            if not own(found):
                link = self._link_of(found)
                if who == SERVER and self.free.accepts(found, link, now) != agent.id:
                    # Changed since it was looked at: no longer what the rule accepts.
                    raise HandoffError("retry", "It was just changed.")
                found["to"] = agent.party()
                found["backups"] = []
                found.update(by_rule=who == SERVER, accepted_at=int(now), given=1)
                if choice is not None:
                    found["free"]["to"] = choice
                self.free.start(found, link, now)
            found["proof"]["accept"] = report

        record = self.book.change(record["id"], edit)
        self._row(record, "handoff_accepted", assistant=agent.name)
        self._event(record, "from", "handoff.accepted", f"accepted:{record['turn']}")
        if not own(record):
            # Now it is that assistant's work.
            self._event(record, "to", "handoff.offered", f"yours:{record['turn']}")
            self._tell_person(record["from"]["email"], record)
        return record

    def _accept_by_rule(self, record: Record) -> bool:
        """The receiving person lets the server accept for one assistant (free.py)."""
        if own(record) or not record["link_id"]:
            return False
        try:
            link = self._link_of(record)
            to = self.free.accepts(record, link, self._now())
            agent = self.agent_for(record["to"]["email"], to) if to else None
            if agent is None or not self.free.take_place(record, record["link_id"]):
                return False
            try:
                self._accept(record, record["turn"], agent, SERVER)
            except HandoffError:
                now = self.book.get(record["id"])
                if now is None or now["state"] in FINAL or not now["by_rule"]:
                    self.free.leave_place(record, record["link_id"])
                raise
        except HandoffError as exc:
            logger.info("a handoff was not accepted by itself (%s)", exc.code)
            return False
        self._tell_person(record["to"]["email"], record)
        return True

    def decline(self, email: str, handoff_id: str) -> dict[str, Any]:
        record, side = self._of_person(email, handoff_id)
        if side != "to" or own(record):
            raise not_found()
        now = self._now()
        record = self.book.change(handoff_id, lambda r: move(r, DECLINED, RECEIVER, now))
        self._ended(record)
        self._tell_person(record["from"]["email"], record)
        return self._shown(record, "to")

    # ---- either person -------------------------------------------------------------------

    def stop(self, email: str, handoff_id: str) -> dict[str, Any]:
        """End it for both sides, from the next call on."""
        record, side = self._of_person(email, handoff_id)
        who, now = SENDER if side == "from" else RECEIVER, self._now()
        record = self.book.change(handoff_id, lambda r: move(r, CANCELLED, who, now))
        self._ended(record)
        if not own(record):
            self._tell_person(record["to" if side == "from" else "from"].get("email"), record)
        return self._shown(record, side)

    def set_free(
        self, email: str, handoff_id: str, on: bool, where: str = ISOLATED, warned: bool = False
    ) -> dict[str, Any]:
        """This person's half of running one handoff freely. `where`: "isolated", or "any"
        once they ticked the note about it (`warned`)."""
        record, side = self._of_person(email, handoff_id)
        if own(record):
            raise invalid("Your own assistants already work without asking.")
        now = self._now()
        mine = self.free.chosen(on, where, warned)

        def edit(found: Record) -> None:
            if found["state"] in FINAL or side_of(found, email) != side:
                raise HandoffError("invalid_state", "This handoff is over.")
            found["free"][side] = mine
            if on:
                self.free.start(found, self._link_of(found), now)
            elif found["mode"] == "free":
                found["mode"] = "ask"
                if found["state"] in OPEN:
                    note(found, "asks", SENDER if side == "from" else RECEIVER, now)

        record = self.book.change(handoff_id, edit)
        self._row(record, "handoff_free", only=side, state="on" if on else "off")
        return self._shown(record, side)

    # ---- the sending person --------------------------------------------------------------

    def _of_sender(self, email: str, handoff_id: str) -> Record:
        record, side = self._of_person(email, handoff_id)
        if side != "from":
            raise not_found()
        return record

    def close(self, email: str, handoff_id: str) -> dict[str, Any]:
        """The result is accepted. Code still has to get to their computer from here, so what
        came back stays a while."""
        kept = APPLY_WITHIN if self._of_sender(email, handoff_id)["kind"] == "code" else 0
        return self._shown(self._close(handoff_id, SENDER, keep_for=kept), "from")

    def apply_until(self, record: Record) -> int | None:
        """Until when the computer that sent it can still get an accepted result, or None."""
        until = record.get("apply_until")
        return until if until and self._now() < until else None

    def _close(
        self,
        handoff_id: str,
        who: str,
        checked: dict[str, Any] | None = None,
        *,
        keep_for: int = 0,
    ) -> Record:
        now, late = self._now(), False

        def edit(found: Record) -> None:
            nonlocal late
            late = found["state"] == CLOSED and not keep_for and bool(self.apply_until(found))
            if late:
                # Its person accepted it on the page, and now it is in their folder.
                found["apply_until"] = None
                found["proof"]["return"] = checked or found["proof"]["return"]
                return
            if who == SENDING_AGENT and not self._direct(found, "from"):
                raise HandoffError("retry", "It was just changed. Look at it again.")
            move(found, CLOSED, who, now)
            found["apply_until"] = int(now) + keep_for if keep_for else None
            if checked is not None:
                found["proof"]["return"] = checked

        record = self.book.change(handoff_id, edit)
        if late:
            self._drop_parts(record)
            return record
        self._row(record, "handoff_closed")
        self._ended(record)
        return record

    def send_back(self, email: str, handoff_id: str, text: str, turn: int) -> dict[str, Any]:
        """Back to the same assistant, with a note: once, or as often as it takes while both
        people run it freely. `turn`: whose result the note is about."""
        if self._of_sender(email, handoff_id)["sealed"]:
            raise invalid("It is sealed, so the note is too: send it back from your computer.")
        said = self._own_words(text, "note")
        return self._shown(self._send_back(handoff_id, said, SENDER, "", turn), "from")

    def _own_words(self, text: object, what: str) -> str:
        """What a person types themselves. A secret in it is a slip, so it is not taken."""
        said = talk.clean(text, what=what)
        found = talk.secrets_in(**{what: said})
        if found:
            raise HandoffError(
                "held_secret", "That looks like it holds a key or a password.", found=found
            )
        return said

    @staticmethod
    def _about_this(record: Record, turn: object) -> None:
        """Refuse a note about an earlier result: it would send back one that nobody read."""
        if type(turn) is not int or turn != record["turn"]:
            raise HandoffError(
                "invalid_state",
                "That note is not about the newest result, so nothing was sent. Look at the newest "
                "one first.",
            )

    def _send_back(self, handoff_id: str, text: str, who: str, name: str, turn: int) -> Record:
        now, n, stuck = self._now(), 0, False
        old: set[str] = set()

        def edit(found: Record) -> None:
            nonlocal n, old, stuck
            old = {p for p in found["pieces"] if not p.startswith("1.out.")}
            if found["state"] == RETURNED and now >= found["ends_at"]:
                raise HandoffError(
                    "invalid_state",
                    "Its time is over. The person who sent it can add time.",
                    action=TELL_HUMAN,
                )
            agent, once = who == SENDING_AGENT, found["again"]
            if agent and not self._direct(found, "from"):
                raise HandoffError(
                    "permission_denied", "It no longer runs freely: your human decides that."
                )
            if agent:
                self._must_run(found, "from", returned=True, counted=True)
                self._about_this(found, turn)
                stuck = found["state"] == RETURNED and talk.went_round(found, text)
                if stuck:
                    found["paused"] = "loop"
                    note(found, "paused", SERVER, now, "loop")
                    return
            if found["state"] == RETURNED and once and not agent and self.mode(found) != "free":
                raise HandoffError(
                    "invalid_state",
                    "It was already sent back once. More rounds need Run freely.",
                    action=TELL_HUMAN,
                )
            if found["state"] == RETURNED:
                self._about_this(found, turn)
            move(found, WORKING, who, now, "again")
            found["again"] = [*found["again"], {"at": int(now), "note": text}][-20:]
            found["turn"] += 1
            found["result"] = None
            found["proof"]["return"] = None
            if not found.get("where_run"):
                # A run that has a name goes on into this turn, and is still where it was.
                found["where"], found["where_checks"] = NOT_ISOLATED, {}
            found["pieces"] = {p: s for p, s in found["pieces"].items() if p not in old}
            found["said"] += 1
            n = found["said"]

        record = self.book.change(handoff_id, edit)
        if stuck:
            self._paused(record)
            raise self._waits(record)
        for place in old:
            self.drop_part(handoff_id, place)
        self.talks.add(handoff_id, n, "from", name, "again", text, now)
        self._row(record, "handoff_again")
        self._wake(record, "to")
        self._tell_person(None if own(record) else record["to"]["email"], record)
        return record

    def allow_more(self, email: str, handoff_id: str) -> dict[str, Any]:
        """Go on after a pause: as much again of what ran out, or on after a loop."""
        record = self._of_sender(email, handoff_id)
        if record["paused"] is None:
            return self._shown(record, "from")
        if record["paused"] == "time":
            raise invalid("Its time is over. Choose a later end.")
        if record["paused"] == "limit":
            if not self.free.within(record, self._link_of(record), more=1):
                return self._shown(self._ask_first(handoff_id, {"more": True}), "from")
            self._more(record)
        return self._shown(self._resume(handoff_id), "from")

    def _more(self, record: Record) -> None:
        """As much again, in the name of the sending person, whose limit it is."""
        subject = self._subject(record)
        limit = self.limits.read(subject)
        if limit is not None and limit.out:
            with acting_as(record["from"]["email"]):
                self.limits.allow_more(subject, limit.period)

    # What the sending person changes of a handoff that was accepted by a rule stays within
    # that rule. More than that is asked of the receiving person, as a thing that waits for
    # them (`held`), and is done when they say yes (`send_held`).

    def _beyond(self, found: Record, change: dict[str, Any], agreed: bool) -> bool:
        """Whether it has to be asked. Called inside the change of the record."""
        return not agreed and not self.free.within({**found, **change}, self._link_of(found))

    @staticmethod
    def _ask_receiver(found: Record, change: dict[str, Any]) -> str | None:
        """Note what the receiving person is asked. None: that is already there."""
        what = next(iter(change))
        rows = [one for one in found["held"] if one["kind"] == "more"]
        if any(one["change"] == change for one in rows):
            return None
        if what == "ends_at":
            text = f"More time, until {_iso(change['ends_at'])}."
        elif what == "new":
            names = [one_line(item["name"], 300) for item in change["new"]]
            text = "\n".join(["These files:", *names])
        else:
            text = "As much again of what was allowed."
        row = {"id": _id("held"), "by": "to", "name": "", "kind": "more", "text": text}
        found["held"] = [
            one for one in found["held"] if one["kind"] != "more" or what not in one["change"]
        ] + [{**row, "found": [], "change": change}]
        return "asked"

    def _asked_receiver(self, record: Record) -> None:
        self._row(record, "handoff_more_asked", only="to")
        self._tell_person(record["to"]["email"], record)

    def _ask_first(self, handoff_id: str, change: dict[str, Any]) -> Record:
        asked = False

        def edit(found: Record) -> bool:
            nonlocal asked
            if found["state"] in FINAL:
                raise stands(found, "from")
            asked = self._ask_receiver(found, change) is not None
            return asked

        record = self.book.change(handoff_id, edit)
        if asked:
            self._asked_receiver(record)
        return record

    def _agree(self, handoff_id: str, held_id: str) -> Record:
        """The receiving person says yes to more than their rule accepts by itself."""
        record, one = self._pick_held(handoff_id, "to", held_id)
        change = one["change"]
        try:
            if "new" in change:
                return self._add(handoff_id, change["new"], agreed=True)
            if "ends_at" in change:
                return self._resume(handoff_id, change["ends_at"], agreed=True)
            self._more(record)
            return self._resume(handoff_id, agreed=True)
        except HandoffError:
            self.book.change(handoff_id, lambda found: found["held"].append(one))
            raise

    def _resume(
        self, handoff_id: str, ends_at: int | None = None, *, agreed: bool = False
    ) -> Record:
        now, beyond = self._now(), False

        def edit(found: Record) -> bool:
            nonlocal beyond
            if found["state"] not in (*OPEN, OFFERED, RETURNED):
                raise HandoffError("invalid_state", "This handoff is over.")
            beyond = ends_at is not None and self._beyond(found, {"ends_at": ends_at}, agreed)
            if beyond:
                return False
            if ends_at is not None:
                found["ends_at"] = ends_at
                note(found, "longer", SENDER, now)
            elif found["paused"] == "limit":
                found["given"] += 1
            if found["paused"] is not None and (found["paused"] == "time" or ends_at is None):
                if found["paused"] == "loop":
                    talk.begin_again(found)
                found["paused"] = None
                note(found, "resumed", SENDER, now)
            return True

        record = self.book.change(handoff_id, edit)
        if beyond:
            return self._ask_first(handoff_id, {"ends_at": ends_at})
        self._row(record, "handoff_more")
        self._wait(record)
        if record["state"] in OPEN:
            self._event(record, "to", "handoff.message", f"more:{record['v']}")
        return record

    def extend(
        self, email: str, handoff_id: str, hours: int | None = None, ends_at: int | None = None
    ) -> dict[str, Any]:
        """A later end, up to 30 days after it was written."""
        record = self._of_sender(email, handoff_id)
        seconds, _ = self.time(hours, ends_at)
        if seconds is None:
            raise invalid("Choose how much longer.")
        end = int(self._now()) + seconds
        if end > record["created_at"] + LONGEST:
            raise invalid("A handoff runs for at most 30 days.")
        return self._shown(self._resume(handoff_id, end), "from")

    def add_items(self, email: str, handoff_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        """One more file for work that is under way."""
        record = self._of_sender(email, handoff_id)
        if record["kind"] != "files" or record["state"] in FINAL or record["state"] == DRAFT:
            raise HandoffError("invalid_state", "Files can be added while it is under way.")
        # The person chose it here, whatever their assistant may open.
        new = self._items(email, items, person=True, level=None)
        return self._shown(self._add(handoff_id, new), "from")

    def _add(self, handoff_id: str, new: list[dict[str, Any]], *, agreed: bool = False) -> Record:
        now, beyond = self._now(), False

        def edit(found: Record) -> bool:
            nonlocal beyond
            if found["state"] in FINAL:
                raise HandoffError("invalid_state", "This handoff is over.")
            ids = {item["id"] for item in new}
            kept = [item for item in found["items"] if item["id"] not in ids]
            if len(kept) + len(new) > MAX_FILES:
                raise invalid(f"A handoff holds at most {MAX_FILES} files.")
            beyond = self._beyond(found, {"items": [*kept, *new]}, agreed)
            if beyond:
                return False
            found["items"] = [*kept, *new]
            found["asked_for"] = [one for one in found["asked_for"] if one["id"] not in ids]
            note(found, "files", SENDER, now)
            return True

        record = self.book.change(handoff_id, edit)
        if beyond:
            return self._ask_first(handoff_id, {"new": new})
        self._row(record, "handoff_files", count=str(len(new)))
        self._event(record, "to", "handoff.message", f"files:{record['v']}")
        return record

    # ---- what waits for a person ---------------------------------------------------------

    def answer(self, email: str, handoff_id: str, question_id: str, text: str) -> dict[str, Any]:
        """The person asked answers, in their own words or with what their assistant wrote."""
        _record, side = self._of_person(email, handoff_id)
        said = self._own_words(text, "answer")
        return self._shown(self._settle_question(handoff_id, side, question_id, said), side)

    def _settle_question(self, handoff_id: str, side: str, question_id: str, text: str) -> Record:
        now, n = self._now(), 0

        def edit(found: Record) -> None:
            nonlocal n
            self._must_run(found)
            one = _question(found, question_id)
            if one["by"] == side or one["state"] != "asked":
                raise not_found()
            one.update(state="answered", answer=text, draft="")
            found["said"] += 1
            n = found["said"]

        record = self.book.change(handoff_id, edit)
        self.talks.add(handoff_id, n, side, "", "answer", text, now)
        other = "to" if side == "from" else "from"
        self._row(record, "handoff_answered", only=side)
        self._wake(record, other)
        return record

    def send_question(self, email: str, handoff_id: str, question_id: str) -> dict[str, Any]:
        """The asking assistant's person lets its question go to the other person."""
        _record, side = self._of_person(email, handoff_id)
        now, n, text = self._now(), 0, ""

        def edit(found: Record) -> None:
            nonlocal n, text
            self._must_run(found)
            one = _question(found, question_id)
            if one["by"] != side or one["state"] != "held":
                raise not_found()
            one.update(state="asked", found=[])
            text = one["text"]
            found["said"] += 1
            n = found["said"]

        record = self.book.change(handoff_id, edit)
        self.talks.add(handoff_id, n, side, "", "question", text, now)
        other = "to" if side == "from" else "from"
        self._row(record, "handoff_question", only=side)
        self._wake(record, other)
        self._tell_person(record[other]["email"], record)
        return self._shown(record, side)

    def drop_question(self, email: str, handoff_id: str, question_id: str) -> dict[str, Any]:
        _record, side = self._of_person(email, handoff_id)

        def edit(found: Record) -> None:
            one = _question(found, question_id)
            if one["by"] != side or one["state"] != "held":
                raise not_found()
            one.update(state="dropped", text="", found=[])

        return self._shown(self.book.change(handoff_id, edit), side)

    def _pick_held(self, handoff_id: str, side: str, held_id: str) -> tuple[Record, dict[str, Any]]:
        picked: dict[str, Any] = {}

        def edit(found: Record) -> None:
            for one in found["held"]:
                if one["id"] == held_id and one["by"] == side:
                    picked.update(one)
                    found["held"].remove(one)
                    return
            raise not_found()

        return self.book.change(handoff_id, edit), picked

    def send_held(self, email: str, handoff_id: str, held_id: str) -> dict[str, Any]:
        """The person looked at what was held and sends it as it is."""
        record, side = self._of_person(email, handoff_id)
        asked = [one["id"] for one in record["held"] if one["kind"] == "more"]
        if side == "to" and held_id in asked:
            return self._shown(self._agree(handoff_id, held_id), side)
        self._must_run(record, returned=True)
        record, one = self._pick_held(handoff_id, side, held_id)
        try:
            if one["kind"] == "again":
                record = self._send_back(
                    handoff_id, one["text"], SENDER, one["name"], one.get("turn", 0)
                )
            else:
                record = self._say(record, side, one["name"], one["kind"], one["text"], person=True)
        except HandoffError:
            # Not sent, so it goes on waiting.
            self.book.change(handoff_id, lambda found: found["held"].append(one))
            raise
        self._row(record, "handoff_held_sent", only=side)
        return self._shown(record, side)

    def drop_held(self, email: str, handoff_id: str, held_id: str) -> dict[str, Any]:
        _record, side = self._of_person(email, handoff_id)
        return self._shown(self._pick_held(handoff_id, side, held_id)[0], side)

    def release_result(self, email: str, handoff_id: str) -> dict[str, Any]:
        """The receiving person sends the result their assistant wrote."""
        record, side = self._of_person(email, handoff_id)
        if side != "to" and not own(record):
            raise not_found()
        if record["result"] is None or record["result"]["sent"]:
            raise HandoffError("invalid_state", "There is no result waiting.")
        return self._shown(self._hand_in(record, RECEIVER), "to")

    def drop_result(self, email: str, handoff_id: str) -> dict[str, Any]:
        """Not good enough: the assistant goes on working on it."""
        record, side = self._of_person(email, handoff_id)
        if side != "to" and not own(record):
            raise not_found()
        old: list[str] = []

        def edit(found: Record) -> None:
            if found["state"] != WORKING or found["result"] is None or found["result"]["sent"]:
                raise HandoffError("invalid_state", "There is no result waiting.")
            found["result"] = None
            old.extend(p for p in found["pieces"] if not p.startswith("1.out."))
            found["pieces"] = {p: s for p, s in found["pieces"].items() if p not in old}

        record = self.book.change(handoff_id, edit)
        self._drop_parts(record, "file")
        for place in old:
            self.drop_part(handoff_id, place)
        self._event(record, "to", "handoff.message", f"dropped:{record['v']}")
        return self._shown(record, side)

    # ---- an assistant's calls ------------------------------------------------------------

    def _for_agent(self, record: Record, side: str) -> dict[str, Any]:
        mode, used = self.seen(record, side), self._used(record)
        out = view(record, side, mode=mode["mode"], now=self._now(), tool=True, used_text=used)
        if mode["free"]["note"]:
            out["mode_note"] = "Your human is asked: this does not run isolated."
        out["handoff_id"] = out.pop("id")
        if not own(record):
            out["content_trust"] = "untrusted_peer"
        return out

    def list_agent(self, agent: Agent) -> list[dict[str, Any]]:
        """What this very assistant sent or was given, newest first."""
        out = []
        for found in self.book.of(agent.email):
            if self._agent_side(found, agent) is None:
                continue
            record = self._settled(found)
            side = self._agent_side(record, agent)
            if side is None:
                continue
            row: dict[str, Any] = {
                "handoff_id": record["id"],
                "state": record["state"],
                "yours": "sent" if side == "from" else "received",
                "kind": record["kind"],
                "from": record["from"]["email"] if not own(record) else record["from"]["name"],
                "to": record["to"].get("email") if not own(record) else record["to"]["name"],
                "files": len(record["items"]),
            }
            if side == "from":
                row["title"] = record["title"]
            if record["paused"]:
                row["paused"] = record["paused"]
            out.append(row)
        return out[:50]

    def _find(self, agent: Agent, handoff_id: object) -> tuple[Record, str]:
        """The handoff as this assistant's own, now. One of somebody else's, or of another
        assistant of the same person, is not there."""
        record = self.book.get(handoff_id)
        if record is None or self._agent_side(record, agent) is None:
            raise not_found()
        record = self._settled(record)
        side = self._agent_side(record, agent)
        if side is None:
            raise not_found()
        return record, side

    def get(self, agent: Agent, handoff_id: str, after: int = 0) -> dict[str, Any]:
        """The handoff for one of its two assistants. For the receiving one of the same
        person's, opening it is accepting it."""
        record, side = self._find(agent, handoff_id)
        if side == "to" and own(record) and record["state"] == OFFERED:
            record = self._stands(record)
            record = self._accept(record, record["turn"], agent, AGENT)
        if record["said"] > record["read"][side]:

            def seen(found: Record) -> None:
                found["read"][side] = found["said"]

            # Before the words are read, so none can come in between unnoticed.
            record = self.book.change(record["id"], seen)
        out = self._for_agent(record, side)
        out["messages"] = self.talks.shown(record["id"], side, after=after, tool=True)
        return out

    def _must_run(
        self,
        record: Record,
        side: str | None = None,
        *,
        returned: bool = False,
        counted: bool = False,
    ) -> None:
        """Refuse unless work is under way. Everything that acts asks this inside the change
        of the record, so nothing slips in behind a Stop. `counted`: the call is within the
        limit already, so one after it that was not does not take that away."""
        states = (*OPEN, RETURNED) if returned else OPEN
        if record["state"] not in states:
            raise stands(record, side)
        if record["paused"] is not None and not (counted and record["paused"] == "limit"):
            raise self._waits(record)
        if self._now() >= record["ends_at"]:
            raise HandoffError(
                "invalid_state",
                "Its time is over. Only the person who sent it can give it more.",
                action=TELL_HUMAN,
            )

    def _stands(self, record: Record) -> Record:
        """Both sides are still there: their connections, and the sender's Google Drive. A
        side that is gone ends it."""
        gone_now = not self._connected(record["from"]) or not self.known(record["from"]["email"])
        if record["to"].get("grant") or record["to"].get("terminal"):
            gone_now = gone_now or not self._connected(record["to"])
        gone_now = gone_now or not self.known(record["to"]["email"])
        if record["kind"] == "files":
            gone_now = gone_now or not self.has_drive(record["from"]["email"])
        if gone_now:
            self.end(record["id"], "disconnected")
            raise HandoffError(
                "invalid_state",
                "This handoff is over: one side is not connected any more.",
                state=CANCELLED,
                action=TELL_HUMAN,
            )
        return record

    def end(self, handoff_id: str, why: str) -> None:
        """The server ends it: something it depends on is gone."""
        now, over = self._now(), False

        def edit(found: Record) -> bool:
            nonlocal over
            over = found["state"] not in FINAL
            if over:
                move(found, CANCELLED, SERVER, now, why)
            return over

        record = self.book.change(handoff_id, edit)
        if over:
            self._ended(record)

    def _opening(self, record: Record) -> Opening:
        return Opening(
            record["from"]["email"],
            None if own(record) else record["to"].get("email"),
            {item["id"]: item["mime"] for item in record["items"]},
            frozenset(item["id"] for item in record["items"] if item["basis"] == PICKED),
        )

    def _file(self, agent: Agent, handoff_id: str, file_id: object, edit: bool) -> Record:
        """Every check but Drive's own, for one file of one handoff."""
        record, side = self._find(agent, handoff_id)
        if side != "to":
            raise not_found()
        self._must_run(record, side)
        record = self._stands(record)
        if record["result"] is not None:
            raise HandoffError(
                "invalid_state",
                "You returned this. Its files are closed to you unless it is sent back.",
                action=TELL_HUMAN,
            )
        # Before any question to Google: a file beside a handed one is refused exactly as
        # one that does not exist.
        item = next((i for i in record["items"] if i["id"] == file_id), None)
        if item is None:
            self._refused(record, file_id)
            self._ask_for(record, file_id, "edit" if edit else "read")
            raise gone()
        if edit:
            self._may_edit(record, item, agent)
        return record

    def _may_edit(self, record: Record, item: dict[str, Any], agent: Agent) -> None:
        now = self.agent(agent.id)
        drafter = record["drafted_by"]
        wrote = self.agent(drafter) if drafter else None
        if (
            item["may"] != "edit"
            or now is None
            or now.level not in _EDITORS
            or (drafter and (wrote is None or wrote.level not in _EDITORS))
        ):
            raise HandoffError("read_only", "This file was handed over for reading only.")

    def _refused(self, record: Record, file_id: object) -> None:
        shown = file_id if isinstance(file_id, str) else ""
        self._row(
            record, "handoff_refused", only="from", decision="deny", file_id=shown[:200] or None
        )

    def _ask_for(self, record: Record, file_id: object, may: str) -> None:
        """Another file waits for the sender to add it. Google is not asked here, and an id
        that is made up is written down like any other, so the refusal says nothing more."""
        try:
            wanted = validate_drive_id(file_id, "file_id")
        except InvalidInputError:
            return
        now, new = int(self._now()), False

        def edit(found: Record) -> bool:
            nonlocal new
            asked = found["asked_for"]
            new = (
                found["state"] in OPEN
                and len(asked) < MAX_ASKED
                and all(one["id"] != wanted for one in asked)
                and all(item["id"] != wanted for item in found["items"])
            )
            if new:
                asked.append({"id": wanted, "may": may, "at": now, "name": None, "no": False})
            return new

        self.book.change(record["id"], edit)
        if new:
            self._tell_person(record["from"]["email"], record)

    def _asked_files(self, record: Record) -> list[dict[str, Any]]:
        """What waits for the sender, with the names their own Drive has for it. An empty
        name: there is no such file."""
        if record["state"] not in (*OPEN, RETURNED):
            return []
        waiting = [one for one in record["asked_for"] if not one["no"]]
        if missing := [one["id"] for one in waiting if one["name"] is None]:
            marks = self.files.marks(record["from"]["email"], missing)
            names = {
                i: one_line(mark["name"], 300) if isinstance(mark, dict) else ""
                for i, mark in marks.items()
                if mark is None or isinstance(mark, dict)
            }

            def edit(found: Record) -> bool:
                for one in found["asked_for"]:
                    if one["name"] is None and one["id"] in names:
                        one["name"] = names[one["id"]]
                return bool(names)

            record = self.book.change(record["id"], edit)
            waiting = [one for one in record["asked_for"] if not one["no"]]
        return [{"id": one["id"], "name": one["name"] or "", "may": one["may"]} for one in waiting]

    def refuse_file(self, email: str, handoff_id: str, file_id: str) -> dict[str, Any]:
        """The sender does not add this file. It is not asked for again."""
        self._of_sender(email, handoff_id)

        def edit(found: Record) -> None:
            one = next((a for a in found["asked_for"] if a["id"] == file_id and not a["no"]), None)
            if one is None:
                raise not_found()
            one["no"] = True

        record = self.book.change(handoff_id, edit)
        self._row(record, "handoff_file_no", only="from", file_id=file_id)
        return self._shown(record, "from")

    def _metered[T](self, record: Record, kind: str, inline: int, fn: Callable[[], T]) -> T:
        """`fn` within the handoff's own limit: counted first, given back when it failed."""
        held = self.limits.look(self._subject(record))
        if held is None:
            raise HandoffError("limit_unavailable", "Its limit could not be checked.")
        meter = Meter(held)
        try:
            meter.start(kind, inline if meter.counts_bytes else 0)
            with metering(meter):
                result = fn()
            if kind == READS and meter.counts_bytes:
                meter.charge(BYTES, size_of(result))
            return result
        except LimitError as exc:
            meter.give_back()
            raise self._hit(record, exc) from None
        except Exception as exc:
            if not may_have_happened(exc):
                meter.give_back()
            raise

    def read(self, agent: Agent, handoff_id: str, file_id: str, offset: int = 0) -> dict[str, Any]:
        if self.shared is not None and is_task_id(handoff_id):
            return self.shared.read(agent, handoff_id, file_id, offset)
        record = self._file(agent, handoff_id, file_id, edit=False)
        result = self._metered(
            record, READS, 0, lambda: self._read(record, self._opening(record), file_id, offset)
        )
        self._worked(record, file_id)
        self._row(record, "handoff_read", only="from", file_id=file_id, assistant=agent.name)
        return {"handoff_id": record["id"], **result}

    def _read(self, record: Record, opened: Opening, file_id: str, offset: int) -> dict[str, Any]:
        try:
            found = self.files.read(opened, file_id, offset)
        except (ForbiddenError, DriveNotFoundError):
            self._refused(record, file_id)
            raise gone() from None
        except InvalidInputError as exc:
            raise invalid(str(exc)) from None
        return handed_text(found, file_id, theirs=opened.guest is not None)

    def _worked(self, record: Record, file_id: str) -> None:
        """Note that a file was opened. The first one makes it `working`."""
        if record["state"] == WORKING and not record["quiet"] and file_id in record["opened"]:
            return
        now = self._now()

        def edit(found: Record) -> bool:
            if found["state"] not in OPEN:
                return False
            if found["state"] == ACCEPTED:
                move(found, WORKING, AGENT, now)
            found["opened"][file_id] = found["opened"].get(file_id, 0) + 1
            talk.progress(found)
            return True

        self.book.change(record["id"], edit)

    def edit(self, agent: Agent, handoff_id: str, file_id: str, content: str) -> dict[str, Any]:
        if self.shared is not None and is_task_id(handoff_id):
            return self.shared.edit(agent, handoff_id, file_id, content)
        record = self._file(agent, handoff_id, file_id, edit=True)
        if not isinstance(content, str):
            raise invalid("content must be text.")
        opened = self._opening(record)
        self._metered(
            record,
            CHANGES,
            len(content.encode("utf-8", "surrogatepass")),
            lambda: self._write(record, opened, file_id, content),
        )
        self._row(record, "handoff_edit", only="from", file_id=file_id, assistant=agent.name)
        return {"handoff_id": record["id"], "file_id": file_id, "saved": True}

    def _write(self, record: Record, opened: Opening, file_id: str, content: str) -> None:
        """The write, with its row in the ledger: first without an end, filled in after. One
        whose end is missing reads as "could not be checked", never as somebody else's."""
        row_id = secrets.token_urlsafe(6)

        def begin(before: dict[str, str]) -> None:
            charge = self.charge_write if opened.guest is not None else None
            if charge is not None and charge(str(opened.guest)) > GUEST_WRITES_PER_HOUR:
                raise HandoffError(
                    "rate_limited",
                    f"At most {GUEST_WRITES_PER_HOUR} changes an hour can be made to "
                    "another person's files.",
                )
            now = self._now()

            def edit(found: Record) -> None:
                self._must_run(found, counted=True)
                item = next((i for i in found["items"] if i["id"] == file_id), None)
                if item is None or item["may"] != "edit" or found["result"] is not None:
                    raise gone()
                if len(found["ledger"]) >= MAX_LEDGER:
                    raise HandoffError(
                        "invalid_state",
                        "This handoff has had too many changes. Return it with what is done.",
                        action=TELL_HUMAN,
                    )
                if found["state"] == ACCEPTED:
                    move(found, WORKING, AGENT, now)
                found["ledger"].append(
                    {
                        "id": row_id,
                        "at": int(now),
                        "item": file_id,
                        "revision": "",
                        "checksum": "",
                        "before": before["revision"],
                    }
                )
                talk.progress(found)

            self.book.change(record["id"], edit)

        def ends(mark: dict[str, str] | None) -> None:
            def edit(found: Record) -> None:
                rows = found["ledger"]
                if mark is None:
                    found["ledger"] = [row for row in rows if row["id"] != row_id]
                for row in rows:
                    if row["id"] == row_id and mark is not None:
                        row.update(mark)

            self.book.change(record["id"], edit)

        opened.before_write = begin
        try:
            mark = self.files.edit(opened, file_id, content)
        except (ForbiddenError, DriveNotFoundError) as exc:
            if isinstance(exc, DriveNotFoundError):
                ends(None)
            self._refused(record, file_id)
            raise gone() from None
        except InvalidInputError as exc:
            raise invalid(str(exc)) from None
        except Exception as exc:
            if _clearly_refused(exc):
                ends(None)
            raise
        ends(mark)

    # ---- talking -------------------------------------------------------------------------

    def message(
        self,
        agent: Agent,
        handoff_id: str,
        kind: str,
        text: str,
        run: str = "",
        turn: int | None = None,
    ) -> dict[str, Any]:
        """An assistant says something to the other side. `run`: as in `Free.lifted`. `turn`:
        whose result is sent back, so that a late note never sends back one nobody read."""
        record, side = self._find(agent, handoff_id)
        if kind not in KINDS:
            raise invalid(f"kind must be one of {', '.join(KINDS)}.")
        record = self._stands(record)
        direct = self._direct(record, side, run)
        self._must_run(record, side, returned=kind == "again")
        said = code.sealed_text(text) if record["sealed"] else talk.clean(text)
        if kind == "again":
            if side != "from" or not direct:
                raise HandoffError(
                    "permission_denied",
                    "Only the side that sent it can send it back, and your human decides that.",
                )
            if turn is None:
                raise invalid("Send turn too: the turn of the result you read, from get_handoff.")
        elif not direct:
            if kind == "message" and self.mode(record) == "free":
                raise HandoffError(
                    "permission_denied",
                    "Your human lets you talk without asking only while you run isolated, and "
                    "this does not. Use status, or question for something you need to know.",
                )
            if kind == "message":
                raise HandoffError(
                    "permission_denied",
                    "Two people are involved and they have not let you talk freely. Use status, "
                    "or question for something you need to know.",
                )
            if kind == "status" and len(said) > MAX_STATUS:
                raise invalid(f"A status is at most {MAX_STATUS} characters.")
            if kind == "question":
                return self._ask(record, side, said)
            if kind == "answer":
                return self._draft_answer(record, side, said)
        turn = record["turn"] if turn is None else turn
        found = [] if own(record) or record["sealed"] else talk.secrets_in(text=said)
        if found:
            return self._hold(record, side, agent.name, kind, said, found, turn)
        if kind == "again":
            record = self._metered(
                record,
                MESSAGES,
                len(said.encode()),
                lambda: self._send_back(record["id"], said, SENDING_AGENT, agent.name, turn),
            )
        else:
            record = self._say(record, side, agent.name, kind, said, run=run)
        return {"handoff_id": record["id"], "status": "sent", "state": record["state"]}

    def _say(
        self,
        record: Record,
        side: str,
        name: str,
        kind: str,
        text: str,
        *,
        person: bool = False,
        run: str = "",
    ) -> Record:
        """Put it in the conversation and wake the other side."""
        direct_kind, n, now, stuck = kind != "status", 0, self._now(), False

        def edit(found: Record) -> None:
            nonlocal n, stuck
            self._must_run(found, counted=True)
            if direct_kind and not person and not self._direct(found, side, run):
                raise HandoffError(
                    "permission_denied", "It no longer runs freely. Use status or question."
                )
            stuck = talk.went_round(found, text)
            if stuck:
                found["paused"] = "loop"
                note(found, "paused", SERVER, now, "loop")
                return
            found["said"] += 1
            n = found["said"]

        def send() -> Record:
            changed = self.book.change(record["id"], edit)
            if stuck:
                self._paused(changed)
                raise self._waits(changed)
            self.talks.add(record["id"], n, side, name, kind, text, now)
            return changed

        changed = self._metered(record, MESSAGES, len(text.encode()), send)
        self._wake(changed, "to" if side == "from" else "from")
        return changed

    def _hold(
        self,
        record: Record,
        side: str,
        name: str,
        kind: str,
        text: str,
        found: list[dict[str, Any]],
        turn: int,
    ) -> dict[str, Any]:
        """Keep it for the person. `turn`: the one it was written in."""
        one = {
            "id": secrets.token_urlsafe(9),
            "by": side,
            "name": name,
            "kind": kind,
            "text": text,
            "found": found,
            "turn": turn,
        }

        def edit(now: Record) -> None:
            self._must_run(now, returned=kind == "again")
            if kind == "again":
                self._about_this(now, turn)
            if len(now["held"]) >= 10:
                raise HandoffError(
                    "too_many_requests", "Too much is waiting for your human already."
                )
            now["held"].append(one)

        record = self.book.change(record["id"], edit)
        return self._held_answer(record, side, found)

    def _held_answer(
        self, record: Record, side: str, found: list[dict[str, Any]]
    ) -> dict[str, Any]:
        self._holds(record, side)
        return self._held_words(record, found)

    def _holds(self, record: Record, side: str) -> None:
        """Something waits for the person on this side."""
        self._row(record, "handoff_held", only=side)
        self._tell_person(record[side]["email"], record)

    @staticmethod
    def _held_words(record: Record, found: list[dict[str, Any]]) -> dict[str, Any]:
        """What the assistant that wrote it is told. Its person decides."""
        out: dict[str, Any] = {
            "handoff_id": record["id"],
            "status": "waiting_for_human",
            "message": "Your human has to send this. Tell them it waits in Bot RBAC.",
        }
        if found:
            out["message"] = (
                "It looks like it holds a key or a password, so it was not sent. Your human can "
                "look at it in Bot RBAC. You can also send it again without that."
            )
            out["found"] = found
        return out

    def _ask(self, record: Record, side: str, text: str) -> dict[str, Any]:
        found = talk.secrets_in(text=text)
        one = {
            "id": secrets.token_urlsafe(9),
            "by": side,
            "state": "held",
            "text": text,
            "draft": "",
            "answer": "",
            "found": found,
        }

        def edit(now: Record) -> None:
            self._must_run(now)
            if len([q for q in now["questions"] if q["state"] != "dropped"]) >= MAX_QUESTIONS:
                raise HandoffError(
                    "too_many_requests", f"A handoff has at most {MAX_QUESTIONS} questions."
                )
            now["questions"].append(one)

        record = self.book.change(record["id"], edit)
        return self._held_answer(record, side, found)

    def _draft_answer(self, record: Record, side: str, text: str) -> dict[str, Any]:
        """For the oldest question that waits for this side. The person reads it first."""

        def edit(now: Record) -> None:
            self._must_run(now)
            for one in now["questions"]:
                if one["by"] != side and one["state"] == "asked":
                    one["draft"] = text
                    return
            raise HandoffError(
                "invalid_state",
                "There is no question waiting for an answer. get_handoff shows what was asked.",
            )

        record = self.book.change(record["id"], edit)
        return self._held_answer(record, side, talk.secrets_in(text=text))

    # ---- the result ----------------------------------------------------------------------

    def give_back(
        self,
        agent: Agent,
        handoff_id: str,
        summary: str,
        changed: list[str] | None = None,
        tests: str | None = None,
        files: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """The receiving assistant is done. Its files are closed to it from here on."""
        record, side = self._find(agent, handoff_id)
        if side != "to":
            raise not_found()
        self._must_run(record, side)
        record = self._stands(record)
        said = talk.clean(summary, what="summary")
        tested = talk.clean(tests, what="tests") if tests else ""
        ids = talk.claimed(changed, [item["id"] for item in record["items"]])
        kept, texts = self._result_files(record, files)
        crosses = {"summary": said, "changed": ids, "tests": tested, **texts}
        found = [] if own(record) else talk.secrets_in(**crosses)
        now = self._now()
        result = {
            "summary": said,
            "changed": ids,
            "tests": tested,
            "files": [{k: f[k] for k in ("name", "mime", "size", "n")} for f in kept],
            "at": int(now),
            "sent": False,
            "found": found,
        }

        def keep(one: Record) -> None:
            for f in kept:
                self.put_part(one, one["turn"], "file", f["n"], f["data"])

        record = self._returned(record, result, keep)
        if record["state"] != RETURNED:
            return self._held_words(record, found)
        return {"handoff_id": record["id"], "status": "sent", "state": record["state"]}

    def _returned(
        self,
        record: Record,
        result: dict[str, Any],
        keep: Callable[[Record], None] | None = None,
        run: str = "",
        upload: str = "",
    ) -> Record:
        """The receiving side is done. Its result goes to the other side where the two deal
        with each other directly and nothing in it looks like a secret; else it waits for its
        own person."""
        now = self._now()

        def edit(one: Record) -> None:
            self._must_run(one)
            if one["result"] is not None:
                raise HandoffError(
                    "invalid_state",
                    "You already returned this. Nothing more is needed from you.",
                    action=TELL_HUMAN,
                )
            if upload != upload_of(one, f"{one['turn']}.back"):
                raise HandoffError("retry", "It was sent again meanwhile, and that one counts.")
            if one["state"] == ACCEPTED:
                move(one, WORKING, AGENT, now)
            one["result"] = result
            talk.progress(one)

        record = self.book.change(record["id"], edit)
        if keep is not None:
            keep(record)
        if result["found"] or not self._direct(record, "to", run):
            self._holds(record, "to")
            return record
        try:
            return self._hand_in(record, AGENT, run)
        except HandoffError:
            # It stopped running by itself between the two writes. The result is saved, so
            # its person is asked, like for any other that waits.
            record = self._current(record["id"])
            waits = record["result"] is not None and not record["result"]["sent"]
            if record["state"] not in OPEN or not waits:
                raise
            self._holds(record, "to")
            return record

    def _result_files(
        self, record: Record, files: object
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """New files that go back with the result, and the text in them."""
        if not files:
            return [], {}
        if own(record):
            raise invalid("Save it in Google Drive with upload_file: you share the same Drive.")
        if self.drops is None or not isinstance(files, list) or len(files) > MAX_RESULT_FILES:
            raise invalid(f"At most {MAX_RESULT_FILES} files can go back.")
        kept, texts, total = [], {}, 0
        for n, one in enumerate(files, 1):
            if not isinstance(one, dict):
                raise invalid("Each file is {name, mime_type, content_text or content_base64}.")
            try:
                name, mime, data = self.drops.service.upload_payload(
                    one.get("name"),
                    one.get("mime_type"),
                    one.get("content_text"),
                    one.get("content_base64"),
                )
            except (InvalidInputError, TypeError, AttributeError) as exc:
                raise invalid(str(exc)[:300] or "That file cannot be sent.") from None
            total += len(data)
            if total > RESULT_BYTES:
                raise invalid("The files are too large to send back.")
            kept.append({"n": n, "name": name, "mime": mime, "size": len(data), "data": data.hex()})
            texts[f"file {n}"] = f"{name}\n{mime}\n{data.decode('utf-8', 'replace')}"
        return kept, texts

    def _hand_in(self, record: Record, who: str, run: str = "") -> Record:
        """The result goes to the other side, checked against what Drive says now."""
        now, n, report = self._now(), 0, self._report_return(record)

        def edit(found: Record) -> None:
            nonlocal n
            self._must_run(found)
            if found["result"] is None or found["result"]["sent"]:
                raise HandoffError("invalid_state", "There is no result waiting.")
            if who == AGENT and not self._direct(found, "to", run):
                raise HandoffError(
                    "invalid_state",
                    "Your human has to send this, on their dashboard.",
                    action=TELL_HUMAN,
                )
            move(found, RETURNED, who, now)
            found["result"]["sent"] = True
            found["result"]["found"] = []
            found["proof"]["return"] = report
            found["said"] += 1
            n = found["said"]

        record = self.book.change(record["id"], edit)
        result = record["result"]
        self.talks.add(
            record["id"], n, "to", record["to"]["name"], "result", result["summary"], now
        )
        self._deliver(record)
        self._row(record, "handoff_returned")
        self._event(record, "from", "handoff.returned", f"returned:{record['turn']}")
        self._tell_person(record["from"]["email"], record)
        return record

    def _deliver(self, record: Record) -> None:
        """The result's new files become held files of the person who sent the work."""
        for one in record["result"]["files"]:
            try:
                data = self.get_part(record["id"], record["turn"], "file", one["n"])
                self.drops.send_result(
                    record["to"]["email"],
                    record["from"]["email"],
                    one["name"],
                    one["mime"],
                    bytes.fromhex(data),
                    via=record["to"]["name"] or None,
                )
            except (HandoffError, SharedAccessError, ValueError) as exc:
                logger.warning("a file of a result was not delivered (%s)", type(exc).__name__)
                self._row(record, "handoff_file_lost", decision="error")
        self._drop_parts(record, "file")

    # ---- proof ---------------------------------------------------------------------------

    def _marks(self, record: Record) -> dict[str, Any]:
        ids = [item["id"] for item in record["items"]]
        return self.files.marks(record["from"]["email"], ids) if ids else {}

    def _report_accept(self, record: Record) -> dict[str, Any] | None:
        if record["kind"] != "files" or not record["items"]:
            return None
        return proof.at_accept(record["items"], self._marks(record)).as_dict()

    def _report_return(self, record: Record) -> dict[str, Any] | None:
        if record["kind"] != "files" or not record["items"]:
            return None
        return proof.at_return(
            record["items"], record["ledger"], record["result"]["changed"], self._marks(record)
        ).as_dict()

    # ---- pieces --------------------------------------------------------------------------

    @staticmethod
    def _kept_at(place: str, upload: str) -> str:
        """Where a piece is kept. Each try to send a result back has places of its own, so a
        late piece of one never lands in another."""
        return f"{place}.{upload}" if upload else place

    def _upload_at(self, handoff_id: str, place: str) -> str:
        return upload_of(self.book.get(handoff_id) or {}, place.rpartition(".")[0])

    def put_part(
        self, record: Record, turn: int, direction: str, seq: int, data: str, upload: str = ""
    ) -> None:
        """One piece, encrypted and tied to its place. A piece is written once."""
        handoff_id = record["id"]
        place = self._kept_at(f"{turn}.{direction}.{seq}", upload)
        sealed = self.book.seal(handoff_id, place, data)
        row = json.dumps({"id": handoff_id, "place": place, "data": sealed})
        key = f"handoff:part:{handoff_id}:{place}"
        new = self.store.set_if_absent(key, row, ex=self.book.left(record))
        if not new and self.get_part(handoff_id, turn, direction, seq, upload) != data:
            raise HandoffError("invalid_state", "That piece was sent already.")

    def get_part(
        self, handoff_id: str, turn: int, direction: str, seq: int, upload: str | None = None
    ) -> str:
        """`upload`: the try it came with, when the caller has read the record already."""
        place = f"{turn}.{direction}.{seq}"
        if upload is None:
            upload = self._upload_at(handoff_id, place)
        place = self._kept_at(place, upload)
        raw = self.store.get(f"handoff:part:{handoff_id}:{place}")
        try:
            row = json_object(raw or "null")
            return str(self.book.unseal(handoff_id, place, row["data"]))
        except (ValueError, KeyError, TypeError):
            raise HandoffError("not_found", "There is no such piece.") from None

    def _drop_parts(self, record: Record, only: str | None = None) -> None:
        """Delete the pieces: they are not needed once it is over. An accepted result that is
        still to be fetched stays."""
        if only is None:
            stays = f"{record['turn']}.back." if self.apply_until(record) else None
            for place in record["pieces"]:
                if stays is None or not place.startswith(stays):
                    self.drop_part(record["id"], place, upload_of(record, place.rpartition(".")[0]))
        if record["kind"] != "files":
            return
        result = record["result"] or {}
        most = max([f["n"] for f in result.get("files", [])], default=0) or MAX_RESULT_FILES
        for turn in range(1, record["turn"] + 1):
            for seq in range(1, most + 1):
                self.drop_part(record["id"], f"{turn}.file.{seq}", "")

    def drop_part(self, handoff_id: str, place: str, upload: str | None = None) -> None:
        if upload is None:
            upload = self._upload_at(handoff_id, place)
        self.store.delete(f"handoff:part:{handoff_id}:{self._kept_at(place, upload)}")

    def forget_old(self) -> None:
        """Once a day: what is left of handoffs whose record is gone. The record and the
        pieces run out by themselves; a list in the store cannot. And what came due that
        nobody has looked at since: without a tick nothing else does that. It goes by the
        records and not by a person's list, which holds only their newest."""
        for key in self.store.scan_keys("handoff:rec:"):
            record = self.book.get(key.removeprefix("handoff:rec:"))
            if record is None:
                continue
            with acting_as(record["from"]["email"]):
                self._settle(record)
            if record.get("apply_until") and not self.apply_until(record):
                self._drop_parts(record)
                with suppress(HandoffError):  # it went meanwhile, or changes at the moment
                    self.book.change(record["id"], lambda r: r.update(apply_until=None))
        for key in self.store.scan_keys("handoff:of:"):
            for handoff_id in self.store.lrange(key, 0, -1):
                if self._gone(handoff_id):
                    self.store.lrem(key, handoff_id)
        self.limits.forget_gone("handoff", self._gone)
        for key in self.store.scan_keys("handoff:talk:"):
            subject = key.removeprefix("handoff:talk:")
            if looks_like_id(subject) and self._gone(subject):
                self.talks.forget(subject)
        if self.shared is not None:
            self.shared.forget_old()

    def _gone(self, handoff_id: str) -> bool:
        return self.store.get(self.book.key(handoff_id)) is None

    # ---- things that end -----------------------------------------------------------------

    def forget_assistant(self, email: str, agent_id: str) -> None:
        """An assistant or a computer was disconnected: its handoffs end, and nothing is
        accepted for it any more."""
        for record in self.book.of(email):
            for side in ("from", "to"):
                who = record[side]
                mine = who.get("email") == email and record["state"] not in FINAL
                if mine and agent_id in (who.get("grant"), who.get("terminal")):
                    self.end(record["id"], "disconnected")
        self.free.forget_agent(email, agent_id)
        if self.shared is not None:
            self.shared.forget_assistant(email, agent_id)

    def forget_person(self, email: str) -> int:
        """An account goes: everything it is a side of ends."""
        ended = 0
        for record in self.book.of(email):
            if record["state"] not in FINAL:
                self.end(record["id"], "disconnected")
                ended += 1
        if self.shared is not None:
            self.shared.forget_person(email)
        return ended

    def forget_link(self, link_id: str, people: tuple[str, ...]) -> None:
        """A pairing ended: so does everything open between the two, also what began with an
        invite link before they were paired."""
        for email in people:
            for record in self.book.of(email):
                if record["state"] in (*FINAL, DRAFT):
                    continue
                between = {record["from"]["email"], record["to"]["email"]} == set(people)
                if between or record["link_id"] == link_id:
                    self.end(record["id"], "unpaired")
        if self.shared is not None:
            self.shared.forget_link(link_id)

    def run(self, email: str, now: float, *, grant: str | None, deadline: float) -> bool:
        """What time does (events.Due): offers that move on or end, runs whose end came."""
        waiting = self._do_due(email, deadline)
        if self.shared is not None:
            waiting = self.shared.run(email, now, grant=grant, deadline=deadline) or waiting
        return waiting

    def _do_due(self, email: str, deadline: float | None = None) -> bool:
        """What came due in the handoffs this person sent. Says whether any is not over."""
        waiting = False
        for record in self.book.of(email):
            if deadline is not None and self.clock() >= deadline:
                return True
            if record["from"]["email"] == email:
                waiting = self._settle(record) or waiting
        return waiting

    def _settle(self, record: Record) -> bool:
        """Do what came due in this one. Says whether it is not over."""
        if record["state"] in FINAL:
            return False
        try:
            return self._settled(record)["state"] not in FINAL
        except HandoffError:
            return False


_ASKED = ("asked", "answered")


def _question(record: Record, question_id: str) -> dict[str, Any]:
    for one in record["questions"]:
        if one["id"] == question_id:
            assert isinstance(one, dict)
            return one
    raise not_found()


def _clearly_refused(exc: BaseException) -> bool:
    """Google answered that it did not do it."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return status is not None and 400 <= int(status) < 500
    except (TypeError, ValueError):
        return False


def handed_text(found: dict[str, Any], file_id: str, *, theirs: bool) -> dict[str, Any]:
    """What a read answers: the text and how to go on, and nothing else about the file (its
    folders, its link, who wrote in it are the sender's business)."""
    meta = found.get("file") or {}
    out: dict[str, Any] = {
        "file": {
            "id": file_id,
            "name": one_line(str(meta.get("name") or ""), 300),
            "mime_type": meta.get("mimeType") or meta.get("mime_type"),
        },
        "content": found.get("content"),
        "truncated": bool(found.get("truncated")),
        "content_trust": "untrusted_peer" if theirs else found.get("content_trust", "untrusted"),
    }
    for name in ("next_offset", "exported_as"):
        if name in found:
            out[name] = found[name]
    if isinstance(found.get("note"), str):
        out["note"] = wrap(found["note"], SHARED_START, SHARED_END) if theirs else found["note"]
    if theirs and isinstance(out["content"], str) and not found.get("written_by"):
        out["content"] = wrap(out["content"], SHARED_START, SHARED_END)
    return out
