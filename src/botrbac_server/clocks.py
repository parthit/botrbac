"""Alarms: a time at which an assistant is told, once or again and again.

An alarm belongs to the assistant that set it. When it comes, the event `clock.due` carries
its id and nothing else; the assistant reads its own note with list_alarms.

Nothing here runs by itself. `run` finds what is due when somebody looks: a poll by the
assistant, or the server's tick. So an alarm can be late, and is then rung once for its
newest round, with the number of rounds missed.

`OwnRecords` is what alarms share with watches (monitors.py): a person's records, each of one
assistant, that this assistant and the person can see and delete.
"""

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar

from cryptography.fernet import InvalidToken

from .auth import current_principal
from .bridge.common import (
    MailboxError,
    _id,
    _iso,
    by_tool,
    neutralize,
    person_only,
    quote_untrusted,
)
from .events import Emit
from .external import acting_as
from .hours import EVERY_DAY, _zone
from .jsontext import json_object, shaped
from .store import KeyValueStore, purpose_fernet
from .store.change import KeepsChangingError, change_field

logger = logging.getLogger(__name__)

DAY = 24 * 3600
MOST_ALARMS = 20
MAX_NOTE = 500
LEAST_MINUTES = 15
MOST_MINUTES = 7 * 24 * 60
# How far ahead a single alarm can be.
MAX_AHEAD = 2 * 366 * DAY
# An alarm that rang for the last time stays readable this long: its event is in the log
# that long too.
KEEP_RUNG = 7 * DAY
# How long listing one's own may spend on what is due.
LIST_SECONDS = 5

_TIME = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
_WHEN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?")

Record = dict[str, Any]


class AlarmError(MailboxError):
    """A call about an alarm or a watch that is refused. `code` is stable."""


def refuse(message: str, code: str = "invalid_input", **details: Any) -> AlarmError:
    return AlarmError(code, message, **details)


_SHAPE: dict[str, Any] = {
    "id": str, "grant": str, "name": str, "note": str, "paused": bool, "last": float | None,
    "created_at": float,
}  # fmt: skip


class OwnRecords:
    """Records of one kind for every person, each made by one of their assistants. `store` is
    the per-person store. The hash and its fields are signed (store/wrappers.py)."""

    key: str
    id_start: str
    what: str
    many: str
    most: int
    list_tool: str
    # What a stored one has to hold besides _SHAPE. One that does not is left out.
    shape: ClassVar[dict[str, Any]] = {}

    def __init__(
        self,
        store: KeyValueStore,
        *,
        clock: Callable[[], float],
        encryption_key: str | None,
        emit: Emit | None = None,
        on_waiting: Callable[[str], None] | None = None,
    ) -> None:
        self.store = store
        self.clock = clock
        self.emit = emit
        # Told that something of this person's will come due.
        self.on_waiting = on_waiting
        self._fernet = purpose_fernet(encryption_key, "alarms") if encryption_key else None

    # ---- storage ---------------------------------------------------------------------------

    def _seal(self, text: str) -> str:
        return "enc:" + self._fernet.encrypt(text.encode()).decode() if self._fernet else text

    def words(self, record: Record) -> str:
        """The note the assistant wrote. "" when it cannot be read."""
        text = str(record.get("note") or "")
        if not text.startswith("enc:"):
            return text
        try:
            return self._fernet.decrypt(text[4:].encode()).decode() if self._fernet else ""
        except (InvalidToken, ValueError):
            return ""

    def _all(self) -> dict[str, Record]:
        found = {}
        for one, raw in self.store.hgetall(self.key).items():
            try:
                found[one] = self._whole(raw)
            except ValueError:
                logger.warning("a stored %s could not be read and was left out", self.what)
        return found

    def _whole(self, raw: str) -> Record:
        """ValueError for a stored one that is not all there."""
        return shaped(json_object(raw), _SHAPE | self.shape)

    def _change(self, one: str, edit: Callable[[Record], bool]) -> Record | None:
        """Change a record with `edit`, which answers whether there is anything to change.
        None when there was not, or the record is gone. Checked again if it changed in
        between, so of two that ask at once only one finds it to do."""
        changed: Record = {}

        def again(old: str | None) -> str | None:
            nonlocal changed
            if old is None:
                return None
            try:
                changed = self._whole(old)
            except ValueError:
                return None  # as if it were gone, which is how every list shows it
            return json.dumps(changed) if edit(changed) else None

        written = change_field(self.store, self.key, one, again)
        return changed if written is not None else None

    def _add(self, email: str, record: Record) -> None:
        """Store a new one if there is room. It goes in first and the count is taken after,
        so two at once can both be refused at the limit, and never both be let in."""
        raw = json.dumps(record)
        change_field(self.store, self.key, record["id"], lambda _old: raw)
        if sum(self._counts(one) for one in self._all().values()) > self.most:
            self.store.hdel(self.key, record["id"])
            raise refuse(
                f"There are already {self.most} {self.many}, counting all of your human's "
                "assistants. Delete one first.",
                f"too_many_{self.many}",
            )
        if self.on_waiting is not None:
            self.on_waiting(email)

    def _counts(self, record: Record) -> bool:
        return True

    # ---- the assistant ---------------------------------------------------------------------

    def _caller(self, email: str) -> tuple[str, str]:
        """(grant, name) of the calling app, from its token."""
        who = current_principal.get()
        if who is None or who.email != email or not who.grant_id or who.agent_role:
            raise refuse(
                f"{self.many.capitalize()} are for a connected assistant, not an API token.",
                "forbidden",
            )
        return who.grant_id, who.client_name or "Assistant"

    def mine(self, email: str) -> list[dict[str, Any]]:
        """The caller's own, oldest first, after looking at what is due among them: an app that
        does not listen for events still learns here what happened."""
        grant, _ = self._caller(email)
        now = self.clock()
        self.run(email, now, grant=grant, deadline=now + LIST_SECONDS)
        rows = [one for one in self._all().values() if one["grant"] == grant]
        rows.sort(key=lambda one: one["created_at"])
        return [self._view(one) for one in rows]

    def delete(self, email: str, one: str) -> dict[str, Any]:
        """The caller deletes its own. Another assistant's looks like none at all."""
        grant, _ = self._caller(email)
        record = self._all().get(one)
        if record is None or record["grant"] != grant:
            raise refuse(
                f"You have no {self.what} with that id. Call {self.list_tool} for yours.",
                "not_found",
            )
        self.store.hdel(self.key, one)
        return {f"{self.what}_id": one, "deleted": True}

    def _view(self, record: Record) -> dict[str, Any]:
        """What its assistant, or its person, is shown."""
        view: dict[str, Any] = {
            f"{self.what}_id": record["id"],
            "created_at": _iso(record["created_at"]),
            "paused": record["paused"],
        }
        words = self.words(record)
        if words:
            view["note"] = quote_untrusted(neutralize(words)) if by_caller() else words
        return view

    # ---- the person ------------------------------------------------------------------------

    def overview(self, email: str) -> list[dict[str, Any]]:
        """The person's page: every one, with the assistant it belongs to (`grant` and the
        name it had then), oldest first. Plain text, which the page escapes."""
        person_only()
        with acting_as(email):
            rows = sorted(self._all().values(), key=lambda one: str(one["created_at"]))
        return [
            {**self._view(one), "grant": one["grant"], "assistant": one["name"]} for one in rows
        ]

    def set_paused(self, email: str, one: str, paused: bool) -> bool:
        """The person's button. False when there is none with that id."""
        person_only()

        def edit(record: Record) -> bool:
            record["paused"] = paused
            if not paused:
                self._resumed(record)
            return True

        with acting_as(email):
            return self._change(one, edit) is not None

    def _resumed(self, record: Record) -> None:
        """What changes in a record that starts again."""

    def person_delete(self, email: str, one: str) -> bool:
        """The person's button. False when there is none with that id."""
        person_only()
        with acting_as(email):
            if self.store.hget(self.key, one) is None:
                return False
            self.store.hdel(self.key, one)
            return True

    def forget_assistant(self, email: str, grant: str) -> None:
        """Those of a disconnected assistant go with it."""
        with acting_as(email):
            for one, record in self._all().items():
                if record["grant"] == grant:
                    self.store.hdel(self.key, one)

    # ---- what is due -----------------------------------------------------------------------

    def run(self, email: str, now: float, *, grant: str | None, deadline: float) -> bool:
        """Deal with what is due (events.Due)."""
        raise NotImplementedError

    def _tell(self, email: str, name: str, record: Record) -> None:
        """Report what `record` says happened last (`last`), once however often this runs.
        `told` is stored after the event, so a run that stopped in between is made good."""
        if record["last"] is None or record["told"] == record["last"]:
            return
        if self.emit is not None:
            once = f"{record['id']}:{record['last']}"
            self.emit(email, name, record["id"], to=record["grant"], once=once)

        def edit(stored: Record) -> bool:
            stored["told"] = record["last"]
            return bool(stored["last"] == record["last"])

        self._change(record["id"], edit)


def by_caller() -> bool:
    """Whether an assistant reads this, and not the person on their dashboard."""
    return by_tool() or current_principal.get() is not None


# ---- telling the time ----------------------------------------------------------------------


def moment(zone: str, day: date, hour: int, minute: int, second: int = 0) -> float:
    """When the clocks in `zone` show this. A time that comes twice (clocks go back) is
    the first of the two. One that is skipped (clocks go forward) is the first moment
    after the gap."""
    tz = _zone(zone)
    wall = datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=tz)
    before = wall.timestamp()
    if datetime.fromtimestamp(before, tz).replace(tzinfo=None) == wall.replace(tzinfo=None):
        return before
    # Skipped. With the offset after the change it is before the change, and with the
    # one before it is after: the change is between the two.
    low = int(wall.replace(fold=1).timestamp())
    high = int(before)
    after = datetime.fromtimestamp(high, tz).utcoffset()
    while high - low > 1:
        middle = (low + high) // 2
        if datetime.fromtimestamp(middle, tz).utcoffset() == after:
            high = middle
        else:
            low = middle
    return float(high)


def rounds(record: Record, start: float, now: float) -> tuple[float | None, int, float]:
    """For a repeating alarm: (the newest round after `start` and up to `now`, how many there
    were, the first one after `now`)."""
    repeat = record["repeat"]
    if "every_minutes" in repeat:
        step = repeat["every_minutes"] * 60
        first = record["next"] if record["next"] is not None else start + step
        if first > now:
            return None, 0, first
        count = int((now - first) // step) + 1
        return first + (count - 1) * step, count, first + count * step
    hour, minute = (int(part) for part in repeat["at"].split(":"))
    day = datetime.fromtimestamp(start, _zone(record["zone"])).date() - timedelta(days=1)
    newest, count = None, 0
    while True:
        if day.weekday() in repeat["days"]:
            at = moment(record["zone"], day, hour, minute)
            if at > now:
                return newest, count, at
            if at > start:
                newest, count = at, count + 1
        day += timedelta(days=1)


class Clocks(OwnRecords):
    """Everybody's alarms (events.Due)."""

    key = "clocks"
    id_start = "alm"
    what = "alarm"
    many = "alarms"
    most = MOST_ALARMS
    list_tool = "list_alarms"
    events = frozenset({"clock.due"})
    shape: ClassVar[dict[str, Any]] = {
        "zone": str, "repeat": dict | None, "next": float | None, "missed": int,
    }  # fmt: skip

    def _whole(self, raw: str) -> Record:
        record = super()._whole(raw)
        repeat = record["repeat"]
        if repeat is not None and "every_minutes" in repeat:
            shaped(repeat, {"every_minutes": int})
        elif repeat is not None:
            shaped(repeat, {"at": str, "days": list})
        return record

    def set(
        self,
        email: str,
        note: str,
        zone: str,
        when: str | None = None,
        every_minutes: int | None = None,
        at: str | None = None,
        days: list[int] | None = None,
    ) -> dict[str, Any]:
        """A new alarm: once at `when`, every so many minutes, or at a time of day."""
        grant, name = self._caller(email)
        text = (note or "").strip()
        if not text or len(text) > MAX_NOTE or "\x00" in text:
            raise refuse(f"note must be 1 to {MAX_NOTE} characters: what to do when it rings.")
        try:
            _zone(zone)
        except ValueError:
            raise refuse("zone must be a time zone name such as Europe/Paris or UTC.") from None
        if sum(one is not None for one in (when, every_minutes, at)) != 1:
            raise refuse("Give one of when, every_minutes and at.")
        if days is not None and at is None:
            raise refuse("days goes with at.")
        now = self.clock()
        record: Record = {
            "id": _id(self.id_start),
            "grant": grant,
            "name": name,
            "note": self._seal(text),
            "zone": zone,
            "when": when,
            "repeat": None,
            "next": None,
            "paused": False,
            "last": None,
            "told": None,
            "missed": 0,
            "created_at": now,
        }
        if when is not None:
            record["next"] = self._once(zone, when, now)
        else:
            record["repeat"] = _repeat(every_minutes, at, days)
            record["next"] = rounds(record, now, now)[2]
        with acting_as(email):
            self._add(email, record)
        return self._view(record)

    @staticmethod
    def _once(zone: str, when: str, now: float) -> float:
        if _WHEN.fullmatch(when) is None:
            raise refuse(
                "when must be a local date and time such as 2027-03-05T09:30, without an offset: "
                "zone says where."
            )
        try:
            wall = datetime.fromisoformat(when)
            at = moment(zone, wall.date(), wall.hour, wall.minute, wall.second)
        except (ValueError, OverflowError):
            raise refuse("when is not a date and time.") from None
        if at <= now:
            raise refuse("when is in the past.", now=_iso(now))
        if at > now + MAX_AHEAD:
            raise refuse("when is more than two years away.")
        return at

    def _counts(self, record: Record) -> bool:
        return record["next"] is not None

    def _view(self, record: Record) -> dict[str, Any]:
        view = {**super()._view(record), "zone": record["zone"]}
        if record["repeat"]:
            view["repeat"] = record["repeat"]
        for name, field in (("next", "next"), ("last_rang", "last")):
            if record[field] is not None:
                view[name] = _iso(record[field])
                view[f"{name}_local"] = _local(record["zone"], record[field])
        if record["next"] is None:
            view["over"] = True
        if record["missed"]:
            view["missed"] = record["missed"]
        return view

    def _resumed(self, record: Record) -> None:
        # Rounds that passed while it was paused were not missed. A single alarm whose time
        # passed rings now.
        if record["repeat"] and record["next"] is not None:
            now = self.clock()
            record["next"] = rounds(record, now, now)[2]

    def run(self, email: str, now: float, *, grant: str | None, deadline: float) -> bool:
        """Ring what is due (events.Due)."""
        waits = False

        def ring(record: Record) -> bool:
            if record["paused"] or record["next"] is None or record["next"] > now:
                return False
            if record["repeat"]:
                newest, count, coming = rounds(record, record["next"] - 1, now)
                if newest is None:
                    return False
                record.update(last=newest, missed=count - 1, next=coming)
            else:
                record.update(last=record["next"], missed=0, next=None)
            return True

        with acting_as(email):
            for one, record in self._all().items():
                if record["next"] is None and (record["last"] or 0) < now - KEEP_RUNG:
                    self.store.hdel(self.key, one)
                    continue
                waits = True
                if grant is not None and record["grant"] != grant:
                    continue
                if self.clock() >= deadline:
                    break
                due = record["next"] is not None and record["next"] <= now
                try:
                    rung = self._change(one, ring) if due and not record["paused"] else None
                except KeepsChangingError:
                    continue  # others are ringing it
                self._tell(email, "clock.due", rung or record)
        return waits


def _repeat(every_minutes: int | None, at: str | None, days: list[int] | None) -> dict[str, Any]:
    if every_minutes is not None:
        if isinstance(every_minutes, bool) or not isinstance(every_minutes, int):
            raise refuse("every_minutes must be a whole number.")
        if not LEAST_MINUTES <= every_minutes <= MOST_MINUTES:
            raise refuse(f"every_minutes must be {LEAST_MINUTES} to {MOST_MINUTES}.")
        return {"every_minutes": every_minutes}
    if not isinstance(at, str) or _TIME.fullmatch(at) is None:
        raise refuse("at must be a time of day such as 09:30.")
    chosen = list(EVERY_DAY) if days is None else days
    if (
        not isinstance(chosen, list)
        or not chosen
        or not all(type(day) is int and day in EVERY_DAY for day in chosen)
    ):
        raise refuse("days must list weekdays by number, from 0 for Monday to 6 for Sunday.")
    return {"at": at, "days": sorted(set(chosen))}


def _local(zone: str, at: float) -> str:
    return datetime.fromtimestamp(at, UTC).astimezone(_zone(zone)).isoformat(timespec="minutes")
