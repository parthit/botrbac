"""Hours: when a connected assistant may use something it is otherwise allowed to use.

One rule is a `Window`: what it is about, and when that is open. Who it is for is the
connection (OAuth grant) it is saved with. `what` is one of three sizes:

    "all"            everything the assistant can do here
    a part's name    one part of it (policy.HOUR_PARTS): its files, the mailbox, API keys, ...
    "item:<id>"      one Vault item: a stored value it reads, or an API key it calls with

Rules only ever narrow. With no window for a thing, nothing changes. With one or more, the
thing is open while any of them is, and refused the rest of the time; a window never turns
on a switch, a level or an item the assistant does not have. Every size that covers a call
must be open: an item's window does not open a part that is closed.

A window opens at its start and closes at its end (the end itself is outside), on the
clock of its own time zone. One whose end is not after its start runs past midnight and
belongs to the day it starts on. Clock changes never skip an opening or give it twice: a
start in the skipped hour opens when the clock jumps, and one in the repeated hour opens
the first time only.

Nothing here falls open: a record that is missing when the grant says there is one, that
cannot be read, or that names an unknown time zone closes everything for that assistant.
"""

import json
import re
import secrets
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from .jsontext import json_object

ALL = "all"
ITEM_PREFIX = "item:"
MAX_WINDOWS = 20
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
EVERY_DAY = (0, 1, 2, 3, 4, 5, 6)
ONCE = "once"
# What "Repeat" on the dashboard offers, and the days each means (Monday is 0).
REPEATS: dict[str, tuple[int, ...]] = {
    "daily": EVERY_DAY,
    "weekdays": (0, 1, 2, 3, 4),
    "weekends": (5, 6),
    **{name.lower(): (n,) for n, name in enumerate(DAY_NAMES)},
}
REPEAT_WORDS: dict[str, str] = {
    "daily": "Every day",
    "weekdays": "Weekdays",
    "weekends": "Weekends",
    **{name.lower(): f"{name}s" for name in DAY_NAMES},
    ONCE: "One day only",
}

_WHAT = re.compile(r"[a-z_]{1,30}|item:vi_[A-Za-z0-9_\-]{16,40}")
_CLOCK = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
_ZONE = re.compile(r"[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}")


class HoursError(Exception):
    """A window could not be saved. The message is written for the owner; `field` is the id
    of the box on the page it is about, if it is about one."""

    def __init__(self, message: str, field: str = "") -> None:
        super().__init__(message)
        self.field = field


def item(item_id: str) -> str:
    """What a window about one Vault item says it is about."""
    return ITEM_PREFIX + item_id


@lru_cache(maxsize=64)
def _zone(name: str) -> ZoneInfo:
    """An IANA time zone by name. The names are data that the `tzdata` package brings, so
    they are there on a server image without its own."""
    if len(name) > 64 or _ZONE.fullmatch(name) is None:
        raise ValueError("not a time zone")
    try:
        return ZoneInfo(name)
    except (OSError, KeyError) as exc:  # ZoneInfoNotFoundError is a KeyError
        raise ValueError("not a time zone") from exc


@dataclass(frozen=True)
class Window:
    id: str
    what: str
    start: str  # "05:00", on the clock of `tz`
    end: str
    tz: str
    # The weekdays it starts on (Monday is 0), or the one date it is for.
    days: tuple[int, ...] = EVERY_DAY
    on: str | None = None

    def __post_init__(self) -> None:
        """Every window, new or read back, is one these rules can tell the time by."""
        if not self.id or _WHAT.fullmatch(self.what) is None:
            raise ValueError("bad window")
        if not (_CLOCK.fullmatch(self.start) and _CLOCK.fullmatch(self.end)):
            raise ValueError("bad time")
        if self.start == self.end:
            raise ValueError("empty window")
        if not self.days or not set(self.days) <= set(EVERY_DAY):
            raise ValueError("bad days")
        if self.on is not None:
            date.fromisoformat(self.on)
        _zone(self.tz)

    @classmethod
    def from_dict(cls, data: Any) -> "Window":
        days = data["days"]
        if not isinstance(days, list) or not all(type(d) is int for d in days):
            raise ValueError("bad days")
        strings = [data["id"], data["what"], data["start"], data["end"], data["tz"]]
        if not all(isinstance(s, str) for s in strings):
            raise ValueError("bad window")
        on = data.get("on")
        if on is not None and not isinstance(on, str):
            raise ValueError("bad date")
        ident, what, start, end, tz = strings
        return cls(ident, what, start, end, tz, days=tuple(days), on=on)

    def _span(self, day: date) -> tuple[float, float]:
        """When the window that starts on `day` opens and closes, in epoch seconds."""

        def at(that: date, clock: str) -> float:
            hour, minute = clock.split(":")
            day_of = (that.year, that.month, that.day)
            return datetime(*day_of, int(hour), int(minute), tzinfo=_zone(self.tz)).timestamp()

        last = day + timedelta(days=1) if self.end <= self.start else day
        return at(day, self.start), at(last, self.end)

    def _starts(self, now: float) -> Iterable[date]:
        """The days, in order, whose window could be open now or open next."""
        if self.on is not None:
            return [date.fromisoformat(self.on)]
        today = datetime.fromtimestamp(now, _zone(self.tz)).date()
        near = (today + timedelta(days=n) for n in range(-1, 9))
        return [day for day in near if day.weekday() in self.days]

    def is_open(self, now: float) -> bool:
        return any(a <= now < b for a, b in map(self._span, self._starts(now)))

    def next_open(self, now: float) -> float | None:
        """When it opens next, or None for a one-day window that is over."""
        return next((a for a, _ in map(self._span, self._starts(now)) if a > now), None)

    def words(self) -> str:
        """05:00–05:05, every day (America/New_York)"""
        if self.on is not None:
            when = f"on {self.on}"
        elif self.days == EVERY_DAY:
            when = "every day"
        else:
            named = next((k for k, days in REPEATS.items() if days == self.days), None)
            when = (
                REPEAT_WORDS[named].lower()
                if named in ("weekdays", "weekends")
                else ", ".join(f"{DAY_NAMES[d]}s" for d in self.days)
            )
        return f"{self.start}–{self.end}, {when} ({self.tz})"


def new_window(
    what: str, start: str, end: str, tz: str, repeat: str, on: str = "", *, now: float
) -> Window:
    """A window from the dashboard's form."""
    start, end, tz, on = start.strip(), end.strip(), tz.strip(), on.strip()
    if not (_CLOCK.fullmatch(start) and _CLOCK.fullmatch(end)):
        raise HoursError("Give a start and an end time, such as 05:00 and 05:05.", "hours-start")
    if start == end:
        raise HoursError("The end time must differ from the start time.", "hours-end")
    try:
        _zone(tz)
    except ValueError:
        raise HoursError("Give a time zone such as America/New_York.", "hours-tz") from None
    if repeat != ONCE and repeat not in REPEATS:
        raise HoursError("Choose how often it repeats.")
    if repeat == ONCE:
        try:
            on = date.fromisoformat(on).isoformat()
        except ValueError:
            raise HoursError("Choose the date.", "hours-date") from None
    try:
        window = Window(
            id=secrets.token_hex(6),
            what=what,
            start=start,
            end=end,
            tz=tz,
            days=REPEATS.get(repeat, EVERY_DAY),
            on=on if repeat == ONCE else None,
        )
        over = not window.is_open(now) and window.next_open(now) is None
    except (ValueError, OverflowError):
        raise HoursError("Choose what the hours are for, and a date that exists.") from None
    if over:
        raise HoursError("That time has already passed.")
    return window


@dataclass(frozen=True)
class Closed:
    """Why something cannot be used right now, and when it can."""

    windows: tuple[Window, ...] = ()
    opens_at: float | None = None

    def fields(self) -> dict[str, Any]:
        """What a tool's answer says about it."""
        out: dict[str, Any] = {}
        if self.windows:
            out["hours"] = [w.words() for w in self.windows]
        if self.opens_at is not None:
            out["opens_at"] = utc_text(self.opens_at)
        return out

    def sentence(self) -> str:
        if not self.windows:
            return (
                "The hours saved for this connection can't be read, so everything is closed. "
                "Your human can set them again in Bot RBAC under Connections, Hours."
            )
        when = "; ".join(w.words() for w in self.windows)
        opens = (
            f"It opens next at {utc_text(self.opens_at)}."
            if self.opens_at is not None
            else "It does not open again."
        )
        return (
            f"Your human allows this only at set times: {when}. {opens} "
            "They can change that in Bot RBAC under Connections, Hours."
        )


def utc_text(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Hours:
    """One connection's windows. `unreadable`: there should be some and they cannot be
    told, so everything is closed."""

    windows: tuple[Window, ...] = ()
    unreadable: bool = False

    def closed(self, what: str, now: float | None = None) -> Closed | None:
        """None when `what` may be used now, as far as its own windows go."""
        if self.unreadable:
            return Closed()
        about = tuple(w for w in self.windows if w.what == what)
        moment = time.time() if now is None else now
        if not about or any(w.is_open(moment) for w in about):
            return None
        opens = [at for w in about if (at := w.next_open(moment)) is not None]
        return Closed(about, min(opens, default=None))

    def to_json(self) -> str:
        return json.dumps({"windows": [asdict(w) for w in self.windows]}, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str | None, saved: bool) -> "Hours":
        """`saved`: the grant says hours were written down, so a missing record was
        deleted or tampered with (store.SignedStore reads those as missing)."""
        if raw is None:
            return cls(unreadable=saved)
        try:
            return cls(tuple(Window.from_dict(w) for w in json_object(raw)["windows"]))
        except (ValueError, KeyError, TypeError, OverflowError):
            return cls(unreadable=True)

    def adding(self, window: Window) -> "Hours":
        if self.unreadable:
            # One new window in place of ones nobody can read would open the rest.
            raise HoursError("This assistant’s hours can’t be read. Clear them first.")
        if len(self.windows) >= MAX_WINDOWS:
            raise HoursError(
                f"An assistant can have at most {MAX_WINDOWS} sets of hours. Remove one first."
            )
        if any(replace(w, id=window.id) == window for w in self.windows):
            raise HoursError("Those hours are already set.")
        return Hours((*self.windows, window))

    def without(self, window_id: str) -> "Hours":
        return Hours(tuple(w for w in self.windows if w.id != window_id))


# A caller nobody set hours for.
ANY_TIME = Hours()
