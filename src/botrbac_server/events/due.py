"""Doing what has fallen due: the parts that have such things (`Due` in events/__init__.py),
the tick that goes through the people who have any, and wake-ups that were held back.

Nothing here runs by itself. A poll runs the part its event needs, for its own person.
`GET /internal/tick` (ops.py), `botrbac serve` once a minute and the daily clean-up run
`tick`, for everyone in `events:people`. Two at the same moment are fine: each person is
claimed for one of them, and each part claims each thing it does.
"""

import logging
import time
from collections.abc import Callable
from typing import Any

from ..audit import app_tag
from ..errors import report_exception
from ..external import acting_as
from ..store import KeyValueStore
from . import MAIL, Due
from .log import SEEN_KEY, EventLog

logger = logging.getLogger(__name__)

# Root hash: the people with something to look after, and when each was last looked at.
PEOPLE_KEY = "events:people"
# How long one tick works, and how long a poll waits for the part it needs.
TICK_FOR = 50.0
POLL_FOR = 5.0
# Root key: there while what is done once a day was done today.
DAILY_KEY = "meta:events:daily"


class Runner:
    def __init__(
        self,
        store: KeyValueStore,
        known: Callable[[str], bool],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        # Whether this person still has an account here.
        self.known = known
        self.clock = clock
        self.parts: list[Due] = []
        # Clean-up that looks through the whole store: done by the first tick of a day.
        self.daily: list[Callable[[], None]] = []

    def register(self, part: Due) -> None:
        self.parts.append(part)

    def watch(self, email: str) -> None:
        """This person has something that will fall due. Call it after that thing is stored."""
        self.store.hset(PEOPLE_KEY, email, "0")

    def before_poll(self, email: str, name: str, grant: str | None) -> None:
        """What an assistant's poll for `name` needs done first. An API token has nothing of
        its own that falls due."""
        if grant is None:
            return
        now = self.clock()
        for part in self.parts:
            if name in part.events:
                self._run(part, email, now, grant, now + POLL_FOR)

    def tick(self, budget: float = TICK_FOR) -> int:
        """Look after everyone, whoever waited longest first, until `budget` seconds are used.
        Returns how many people were looked after."""
        deadline = self.clock() + budget
        if self.daily and self.store.set_if_absent(DAILY_KEY, "1", ex=24 * 3600):
            for job in self.daily:
                try:
                    job()
                except Exception as exc:  # noqa: BLE001 - what is due still runs
                    report_exception(exc, where="due:daily")
        waiting = sorted(self.store.hgetall(PEOPLE_KEY).items(), key=lambda row: _when(row[1]))
        done = 0
        for email, last in waiting:
            now = self.clock()
            if now >= deadline:
                break
            if not self._claim(email, last, now):
                continue
            done += 1
            if not self.known(email):
                self.store.hdel(PEOPLE_KEY, email)
            elif not self._look_after(email, now, deadline):
                self.store.hdel(PEOPLE_KEY, email)
                # Something stored just before that took the person off the list would wait for
                # ever: look once more, now that anything newer puts them back itself.
                if self._look_after(email, now, deadline):
                    self.watch(email)
        return done

    def _claim(self, email: str, last: str, now: float) -> bool:
        """Take this person for this tick. False: another tick has them, or they are gone."""
        store: Any = self.store
        swap = getattr(store, "hreplace", None) or store.hswap
        # Never the same value twice, or two ticks in one moment would both have it.
        new = now if now > _when(last) else _when(last) + 0.001
        return bool(swap(PEOPLE_KEY, email, last, f"{new:.3f}"))

    def _look_after(self, email: str, now: float, deadline: float) -> bool:
        # Every part runs, so not `any` over a generator, which stops at the first yes.
        return any([self._run(part, email, now, None, deadline) for part in self.parts])

    def _run(self, part: Due, email: str, now: float, grant: str | None, deadline: float) -> bool:
        try:
            with acting_as(email):
                return part.run(email, now, grant=grant, deadline=deadline)
        except Exception as exc:  # noqa: BLE001 - the next part, and the next person, still run
            report_exception(exc, where=f"due:{type(part).__name__}")
            return True


def _when(raw: str) -> float:
    try:
        return float(raw)
    except ValueError:
        return 0.0


# --- one message wakes once -------------------------------------------------------------------

# A field of `events:seen`: a wake-up held back because the assistant was told another way.
_HELD = "held|"
# An assistant that polled for mail this lately is listening, and has this long to come back.
LISTENING_FOR = 180


class HeldWakes:
    """The wake-ups not sent because the assistant hears of the message as an event. When it
    turns out it did not, the wake-up is sent after all. The mark `bridge:woke:<msg_id>`
    says for both that the message has woken its reader."""

    events: frozenset[str] = frozenset()

    def __init__(
        self,
        log: EventLog,
        mark_of: Callable[[str], str | None],
        wake: Callable[[str], None],
        watch: Callable[[str], None],
    ) -> None:
        self.log = log
        # The mark of a message: "1" woken, "pending" being sent, None neither.
        self.mark_of = mark_of
        # Send the wake-up of a message now, unless it was read or has woken its reader.
        self.wake = wake
        self.watch = watch
        # What an assistant has sent to a web address, and whether it may hear of an event.
        self.heard_by: Callable[[str, str], set[str]] = lambda _email, _grant: set()
        self.may_hear: Callable[[str, str, str], bool] = lambda _email, _grant, _name: True

    def choose(self, email: str, grant: str, names: tuple[str, ...]) -> str:
        """The one event that tells this assistant of something that several could: the first
        it listens for now, else the one it listened for last. It may come back with a place
        in each list it used, and must find this once, in one of those."""
        tag = app_tag(grant)
        seen = self.log.store_for(email).hgetall(SEEN_KEY)
        sent = self.heard_by(email, grant)
        now = self.log.clock()

        def last(name: str) -> tuple[bool, float]:
            polled = _when(seen.get(f"{tag}|{name}", ""))
            until = min(_when(seen.get(f"{tag}|{name}|web", "")), now)
            if name in sent or now - polled < LISTENING_FOR:
                return True, 0.0
            return False, max(polled, until)

        # `max` and `sorted` keep the order of `names` between equals.
        for name in sorted(names, key=last, reverse=True):
            if self.may_hear(email, grant, name):
                return name
        return names[0]

    def told(self, email: str, grant: str, msg_id: str, name: str = MAIL) -> str | None:
        """How this assistant hears of a message just sent to it, if not by its wake-up. `name`
        is the event that tells of it:
        "sent" (its webhook took it), "pending" (being sent) or "listening" (it polls)."""
        held = self.mark_of(msg_id)
        if held == "1":
            return "sent"
        tag = app_tag(grant)
        how = None
        if held is not None:
            how = "pending"
        elif self.log.clock() - self.log.last_listened(email, tag, name) < LISTENING_FOR:
            how = "listening"
        if how is not None:
            at = f"{self.log.clock():.0f}|{how}|{tag}|{name}"
            self.log.store_for(email).hset(SEEN_KEY, _HELD + msg_id, at)
            self.watch(email)
        return how

    def run(self, email: str, now: float, *, grant: str | None, deadline: float) -> bool:
        store = self.log.store_for(email)
        seen = store.hgetall(SEEN_KEY)
        left = False
        for field, raw in seen.items():
            if not field.startswith(_HELD):
                continue
            at, _, rest = raw.partition("|")
            how, _, listener = rest.partition("|")
            if now - _when(at) < LISTENING_FOR or self.log.clock() >= deadline:
                left = True
                continue
            came_back = how == "listening" and _when(seen.get(listener, "")) > _when(at)
            if not came_back:
                self.wake(field.removeprefix(_HELD))
            store.hdel(SEEN_KEY, field)
        return left
